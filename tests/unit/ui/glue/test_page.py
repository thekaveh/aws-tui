from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import OptionList, Static
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.app import AwsTuiApp
from aws_tui.domain.data_catalog import TableFormat
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.duckdb import InMemoryDuckDb
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.context_picker import ContextPicker
from aws_tui.ui.widgets.glue.catalog_view import GlueCatalogView
from aws_tui.ui.widgets.glue.crawlers_view import GlueCrawlersView
from aws_tui.ui.widgets.glue.detail_rows import DetailRows, ResourceListPane
from aws_tui.ui.widgets.glue.iceberg_view import GlueIcebergView
from aws_tui.ui.widgets.glue.jobs_view import GlueJobsView
from aws_tui.ui.widgets.glue.page import GluePage
from aws_tui.ui.widgets.nav_menu import NavMenu
from aws_tui.ui.widgets.option_ids import PLACEHOLDER_OPTION_ID
from aws_tui.ui.widgets.overlay_option_list import OverlayOptionList
from aws_tui.ui.widgets.service_source_header import ServiceSourceHeader
from aws_tui.ui.widgets.service_tab_strip import ServiceTabStrip
from aws_tui.vm.chrome.focus_coordinator_vm import FocusCoordinatorVM, FocusSlot
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue.page_vm import GluePageVM
from aws_tui.vm.nav_menu_vm import NavMenuVM
from aws_tui.vm.service_source_vm import ServiceSourceContext
from aws_tui.vm.services_protocol import ServiceRegistry
from tests.helpers import drain_workers, focus_and_settle, wait_for_queued_callbacks, wait_until
from tests.unit.vm.glue._fake_glue import InMemoryGlue, seeded_glue
from tests.unit.vm.glue.test_iceberg_vm import RecordingInspector


def _build_vm(fake: InMemoryGlue | None = None) -> tuple[GluePageVM, InMemoryGlue]:
    client = fake or seeded_glue()
    hub: MessageHub[Message] = MessageHub()
    vm = GluePageVM(
        client=client,
        connection=Connection(
            name="analytics-dev",
            kind="aws",
            region="us-east-1",
            source="test",
            profile="analytics-dev",
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    return vm, client


class _GlueApp(App[None]):
    _first_run_view = AwsTuiApp._first_run_view
    _focused_transfer_overlay = AwsTuiApp._focused_transfer_overlay

    CSS = """
    Screen { layout: horizontal; }
    GluePage { width: 1fr; }
    #nav-menu { width: 1; min-width: 1; }
    """

    def __init__(
        self,
        vm: GluePageVM,
        *,
        keymap: KeymapStore | None = None,
        source_candidates: tuple[ServiceSourceContext, ...] = (),
    ) -> None:
        super().__init__()
        self._vm = vm
        self._keymap = keymap
        self._source_candidates = source_candidates
        self.source_selections: list[tuple[str, str]] = []
        self.focus_coordinator = FocusCoordinatorVM(
            hub=vm.hub,
            dispatcher=NULL_DISPATCHER,
        )
        self.focus_coordinator.construct()
        self.nav_vm = NavMenuVM(
            registry=ServiceRegistry(),
            hub=vm.hub,
            dispatcher=NULL_DISPATCHER,
        )
        self.nav_vm.construct()

    def compose(self) -> ComposeResult:
        if self._keymap is None:
            yield GluePage(
                self._vm,
                hub=self._vm.hub,
                focus_coordinator=self.focus_coordinator,
                source_candidates=self._source_candidates,
            )
        else:
            yield GluePage(
                self._vm,
                hub=self._vm.hub,
                keymap=self._keymap,
                focus_coordinator=self.focus_coordinator,
                source_candidates=self._source_candidates,
            )
        yield NavMenu(
            vm=self.nav_vm,
            hub=self._vm.hub,
            focus_coordinator=self.focus_coordinator,
            id="nav-menu",
        )

    def on_service_source_header_source_selected(
        self,
        event: ServiceSourceHeader.SourceSelected,
    ) -> None:
        """Stand in for the real app's page swap.

        ``AwsTuiApp`` rebuilds the service page on a committed source change.
        Recording the identity here is enough for the picker-ownership tests:
        what they assert is that the *old* page's deferred work cannot reopen
        a picker after the change, and that needs the page to stay mounted.
        """
        self.source_selections.append((event.connection_name, event.region))

    def on_unmount(self) -> None:
        self.focus_coordinator.dispose()
        self.nav_vm.dispose()


def _focus_target_ids(page: GluePage) -> tuple[str, ...]:
    return tuple(widget.id or "" for _slot, widget in page._focus_targets())


def _cycle_target_ids(
    app: _GlueApp,
    page: GluePage,
    *,
    reverse: bool,
) -> tuple[str, ...]:
    expected_count = len(page._focus_targets())
    app.set_focus(app.query_one("#nav-menu", NavMenu))
    app.focus_coordinator.set_focused_slot(FocusSlot.NAV_MENU)
    visited: list[str] = []
    for _ in range(expected_count):
        page.cycle_focus(reverse=reverse)
        focused = app.focused
        assert focused is not None
        visited.append(focused.id or "")
    page.cycle_focus(reverse=reverse)
    assert app.focused is not None
    assert app.focused.id == visited[0]
    return tuple(visited)


async def _prune_database_option_list(page: GluePage) -> None:
    databases = page.query_one("#glue-databases-pane", ResourceListPane)
    await databases.option_list.remove()

    assert databases.is_mounted
    with pytest.raises(NoMatches, match="OptionList"):
        _ = databases.option_list


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view", "expected_ids"),
    [
        (
            "catalog",
            (
                "glue-source-header",
                "glue-view-tabs",
                "glue-databases-pane-options",
                "glue-tables-pane-options",
                "glue-table-detail-pane-scroll",
                "nav-menu",
            ),
        ),
        (
            "jobs",
            (
                "glue-source-header",
                "glue-run-state-filter",
                "glue-view-tabs",
                "glue-jobs-pane-options",
                "glue-runs-pane-options",
                "glue-job-detail-pane-scroll",
                "nav-menu",
            ),
        ),
        (
            "crawlers",
            (
                "glue-source-header",
                "glue-crawler-state-filter",
                "glue-view-tabs",
                "glue-crawlers-pane-options",
                "glue-crawler-detail-pane-scroll",
                "nav-menu",
            ),
        ),
    ],
)
async def test_glue_views_have_complete_deterministic_focus_rings(
    view: str,
    expected_ids: tuple[str, ...],
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view(view)  # type: ignore[arg-type]
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        assert _focus_target_ids(page) == expected_ids
        assert _cycle_target_ids(app, page, reverse=False) == expected_ids
        assert _cycle_target_ids(app, page, reverse=True) == (
            *reversed(expected_ids[:-1]),
            expected_ids[-1],
        )
        active_id = f"glue-{view}-view"
        assert all(
            active_id in {ancestor.id for ancestor in widget.ancestors_with_self}
            or slot
            in {
                FocusSlot.GLUE_SOURCE,
                FocusSlot.GLUE_FILTER,
                FocusSlot.GLUE_TABS,
                FocusSlot.NAV_MENU,
            }
            for slot, widget in page._focus_targets()
        )


@pytest.mark.asyncio
async def test_glue_ring_projects_to_nav_and_direct_focus_resumes_from_typed_slot() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        tables = app.query_one("#glue-tables-pane-options", OptionList)
        await focus_and_settle(tables)
        await wait_until(
            lambda: (
                tables.has_focus and app.focus_coordinator.focused_slot is FocusSlot.GLUE_SECONDARY
            ),
            what="Glue tables focus reached the coordinator",
        )

        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_SECONDARY
        page.cycle_focus(reverse=False)
        await wait_until(
            lambda: app.query_one("#glue-table-detail-pane-scroll").has_focus,
            what="Glue detail scroll took focus",
        )
        assert app.focused is not None
        assert app.focused.id == "glue-table-detail-pane-scroll"

        app.query_one("#glue-source-header").focus()
        await pilot.pause()
        page.cycle_focus(reverse=True)
        await wait_until(
            lambda: (
                app.query_one("#nav-menu", NavMenu).has_focus
                and app.focus_coordinator.focused_slot is FocusSlot.NAV_MENU
            ),
            what="Glue reverse cycle focused navigation",
        )
        assert app.query_one("#nav-menu", NavMenu).has_focus
        assert app.focus_coordinator.focused_slot is FocusSlot.NAV_MENU


@pytest.mark.asyncio
async def test_glue_refresh_falls_back_to_the_nearest_available_slot() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view("jobs")
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        runs = app.query_one("#glue-runs-pane-options", OptionList)
        app.focus_coordinator.set_focused_slot(FocusSlot.GLUE_SECONDARY)
        app.set_focus(runs)
        await pilot.pause()

        await app.query_one(GluePage).action_select_view("crawlers")
        await wait_until(
            lambda: (
                app.focus_coordinator.focused_slot is FocusSlot.GLUE_DETAIL
                and app.query_one("#glue-crawler-detail-pane-scroll").has_focus
            ),
            what="crawler view projected fallback detail focus",
        )

        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_DETAIL
        assert app.focused is not None
        assert app.focused.id == "glue-crawler-detail-pane-scroll"


@pytest.mark.asyncio
async def test_glue_view_switch_reprojects_focus_before_action_returns() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view("jobs")
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        runs = app.query_one("#glue-runs-pane-options", OptionList)
        runs.focus()
        # `action_select_view` reads `focus_coordinator.focused_slot` into its
        # `reference` BEFORE awaiting the VM, and carries that reference all the
        # way into `_project_focus_slot`. `Widget.focus()` sets
        # `screen.focused` synchronously but only POSTS the Focus event, so
        # until that event is handled the coordinator still holds the startup
        # NAV_MENU -- and NAV_MENU is itself a valid focus target here, so the
        # action faithfully preserves it and this test's GLUE_DETAIL assertion
        # fails. A single `pilot.pause()` was enough on macOS and ubuntu but
        # not on a loaded windows-latest/py3.11 runner, where it failed 1 run
        # in 10 (#235 stress harness). Wait for the precondition itself.
        await wait_until(
            lambda: app.focus_coordinator.focused_slot is FocusSlot.GLUE_SECONDARY,
            what="the runs pane's focus reached the coordinator",
        )
        page = app.query_one(GluePage)

        await page.action_select_view("crawlers")

        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_DETAIL
        assert app.focused is not None
        assert app.focused.id == "glue-crawler-detail-pane-scroll"


@pytest.mark.asyncio
async def test_a_view_switch_keeps_a_picker_the_user_opened_while_the_view_loaded() -> None:
    """A clicked tab projected the old slot after the view loaded.

    The focus left the run-state picker that the user opened during the load,
    and the picker closed.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        databases = app.query_one("#glue-databases-pane", ResourceListPane).option_list
        await focus_and_settle(databases)
        await wait_until(
            lambda: app.focus_coordinator.focused_slot is FocusSlot.GLUE_PRIMARY,
            what="the databases pane's focus reached the coordinator",
        )
        page = app.query_one(GluePage)
        entered, release = asyncio.Event(), asyncio.Event()
        setup = vm.jobs.setup

        async def gated_setup() -> None:
            entered.set()
            await release.wait()
            await setup()

        vm.jobs.setup = gated_setup  # type: ignore[method-assign]
        switch = asyncio.create_task(page.action_select_view("jobs"))
        await wait_until(entered.is_set, what="the Jobs view started to load")
        picker = app.query_one("#glue-run-state-filter", ContextPicker)
        await focus_and_settle(picker)
        picker.open()
        await wait_until(lambda: picker.is_open, what="the run-state picker opened")

        release.set()
        await switch

        assert picker.is_open
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER
        await wait_for_queued_callbacks(picker)
        assert picker.is_open


@pytest.mark.asyncio
async def test_glue_page_composes_source_tabs_and_three_views() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        assert page.query_one("#glue-source-header")
        assert page.query_one("#glue-view-tabs")
        assert page.query_one(GlueCatalogView)
        assert page.query_one(GlueJobsView)
        assert page.query_one(GlueCrawlersView)
        assert page.query_one(GlueCatalogView).display
        assert not page.query_one(GlueJobsView).display
        assert not page.query_one(GlueCrawlersView).display


@pytest.mark.asyncio
async def test_glue_context_controls_keep_source_border_inside_themed_header() -> None:
    vm, _fake = _build_vm()
    await vm.setup()

    class _BuiltinThemeGlueApp(_GlueApp):
        CSS = _GlueApp.CSS + "\n" + ThemeStore().load_builtin("carbon")

    app = _BuiltinThemeGlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        row = page.query_one("#glue-context-row", Horizontal)
        header = page.query_one("#glue-source-header", ServiceSourceHeader)
        source = page.query_one("#glue-source-header-picker", ContextPicker)

        assert row.border_title is None
        assert row.styles.border_top[0] in {"", "none"}
        assert header.styles.border_left[0] in {"", "none"}
        assert source.border_title == "AWS source"
        assert source.styles.border_top[0] in {"solid", "heavy"}
        assert source.styles.border_left[0] in {"solid", "heavy"}
        with pytest.raises(NoMatches):
            page.query_one("#glue-context-pane")


@pytest.mark.asyncio
async def test_open_glue_filter_stays_inside_layout_flow_at_narrow_width() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view("jobs")
    app = _GlueApp(vm)

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        row = page.query_one("#glue-context-row", Horizontal)
        source = page.query_one("#glue-source-header")
        run_filter = page.query_one("#glue-run-state-filter", ContextPicker)
        tabs = page.query_one("#glue-view-tabs", ServiceTabStrip)
        view_host = page.query_one("#glue-view-host")
        before = (row.region, source.region, tabs.region, view_host.region)

        run_filter.open()
        await wait_until(
            lambda: run_filter.is_open and app.focused is run_filter.query_one(OptionList),
            what="Glue run filter overlay opened before geometry comparison",
        )
        # Drain overlay layout before asserting opening does not reflow page geometry.
        await pilot.pause()

        assert (row.region, source.region, tabs.region, view_host.region) == before

        await pilot.press("escape")
        # Drain Escape and layout before asserting closing does not reflow page geometry.
        await pilot.pause()

        assert (row.region, source.region, tabs.region, view_host.region) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keymap", "labels"),
    [
        (None, ("1 catalog", "2 jobs", "3 crawlers")),
        (
            KeymapStore(
                overlay={
                    "glue.catalog": "7",
                    "glue.jobs": "8",
                    "glue.crawlers": "9",
                }
            ),
            ("7 catalog", "8 jobs", "9 crawlers"),
        ),
    ],
)
async def test_glue_tab_labels_resolve_active_keymap(
    keymap: KeymapStore | None,
    labels: tuple[str, str, str],
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm, keymap=keymap)

    async with app.run_test():
        await wait_until(
            lambda: (
                tuple(
                    str(app.query_one(f"#glue-tab-{view}", Static).render())
                    for view in ("catalog", "jobs", "crawlers")
                )
                == labels
            ),
            what="Glue tabs rendered configured shortcut labels",
        )
        assert (
            tuple(
                str(app.query_one(f"#glue-tab-{view}", Static).render())
                for view in ("catalog", "jobs", "crawlers")
            )
            == labels
        )


@pytest.mark.asyncio
async def test_view_actions_switch_views_and_load_them_lazily() -> None:
    vm, fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        page.query_one(GlueCatalogView).query_one(OptionList).focus()
        await page.action_select_view("jobs")
        await wait_until(
            lambda: (
                vm.active_view == "jobs"
                and page.query_one(GlueJobsView).display
                and fake.job_tokens == [None]
            ),
            what="Glue jobs view rendered after lazy loading",
        )
        assert vm.active_view == "jobs"
        assert page.query_one(GlueJobsView).display
        assert fake.job_tokens == [None]

        await page.action_select_view("crawlers")
        await wait_until(
            lambda: (
                vm.active_view == "crawlers"
                and page.query_one(GlueCrawlersView).display
                and fake.crawler_requests == [(None, None)]
            ),
            what="Glue crawlers view rendered after lazy loading",
        )
        assert vm.active_view == "crawlers"
        assert page.query_one(GlueCrawlersView).display
        assert fake.crawler_requests == [(None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view", "action_name", "picker_id"),
    [
        ("jobs", "action_choose_run_state", "glue-run-state-filter"),
        ("crawlers", "action_choose_crawler_state", "glue-crawler-state-filter"),
    ],
)
async def test_named_filter_action_focuses_and_opens_picker(
    view: str,
    action_name: str,
    picker_id: str,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view(view)  # type: ignore[arg-type]
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await getattr(page, action_name)()
        await pilot.pause()

        picker = app.query_one(f"#{picker_id}", ContextPicker)
        assert picker.is_open
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER


def _open_picker_ids(page: GluePage) -> tuple[str, ...]:
    return tuple(picker.id or "" for picker in page.query(ContextPicker) if picker.is_open)


async def _settle_named_filter(app: _GlueApp, picker_id: str) -> ContextPicker:
    """Wait for the named-filter action on ``picker_id`` to finish, and return it.

    The action's last deferred step is ``ContextPicker._focus_options`` handing
    focus to the freshly opened overlay, so that focus landing is the switch's
    completion signal. Waiting on ``is_open`` instead would be circular with the
    assertions every caller then makes about which filters are open.
    """
    picker = app.query_one(f"#{picker_id}", ContextPicker)
    overlay = picker.query_one(OverlayOptionList)
    await wait_until(
        lambda: app.focused is overlay,
        what=f"{picker_id}'s overlay took focus",
    )
    return picker


@pytest.mark.asyncio
async def test_named_filter_action_closes_hidden_filter_from_previous_view() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await page.action_choose_run_state()
        run_filter = await _settle_named_filter(app, "glue-run-state-filter")
        assert run_filter.is_open

        await page.action_choose_crawler_state()
        crawler_filter = await _settle_named_filter(app, "glue-crawler-state-filter")

        assert not run_filter.is_open
        assert crawler_filter.is_open
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER


@pytest.mark.asyncio
async def test_open_named_filter_survives_a_later_child_vm_notification() -> None:
    """A background VM update must not close the filter the user just opened.

    ``GluePage._on_child_vm_changed`` re-projects ``GLUE_FILTER`` after every
    ``vm.crawlers`` / ``vm.jobs`` notification. Before #235 that projection
    focused the picker *trigger*, blurring the open overlay, which
    ``OverlayOptionList.on_blur`` posts as ``Dismissed(lost_focus=True)`` and
    the picker closes.

    Opening a named filter loads that view inline, and the load notifies eight
    properties, so eight such projections are already queued on the page's pump
    when the picker opens on the *picker's* pump. Whichever pump wins decides
    whether the filter survives -- which is why
    ``test_named_filter_action_closes_hidden_filter_from_previous_view`` failed
    only on a loaded windows-latest runner. Driving one notification explicitly
    after the picker has settled reproduces it with no scheduler dependence at
    all.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await page.action_choose_crawler_state()
        crawler_filter = await _settle_named_filter(app, "glue-crawler-state-filter")
        overlay = crawler_filter.query_one(OverlayOptionList)
        assert crawler_filter.is_open

        names = tuple(crawler.name for crawler in vm.crawlers.crawlers)
        assert len(names) > 1
        await vm.crawlers.select_crawler(names[-1])
        await pilot.pause()
        # Drain selection-triggered projection callbacks before checking the open filter retained focus.
        await pilot.pause()

        assert crawler_filter.is_open
        assert app.focused is overlay


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action_name", "picker_id"),
    [
        ("action_choose_run_state", "glue-run-state-filter"),
        ("action_choose_crawler_state", "glue-crawler-state-filter"),
    ],
)
async def test_reprojecting_the_filter_slot_leaves_its_picker_open(
    action_name: str,
    picker_id: str,
) -> None:
    """The app-level entry point onto the slot must be idempotent too.

    ``AwsTuiApp`` projects a coordinated slot onto the page through the public
    ``project_focus_slot``; ``_maybe_focus_active`` reaches the same code from
    the page's own deferred callbacks. Neither may disturb a slot that already
    holds the focus.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await getattr(page, action_name)()
        picker = await _settle_named_filter(app, picker_id)
        overlay = picker.query_one(OverlayOptionList)

        page.project_focus_slot(FocusSlot.GLUE_FILTER)
        # Drain projection events before asserting the open filter retained focus.
        await pilot.pause()

        assert picker.is_open
        assert app.focused is overlay
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_action", "second_action", "open_id", "closed_id", "view"),
    [
        (
            "action_choose_run_state",
            "action_choose_crawler_state",
            "glue-crawler-state-filter",
            "glue-run-state-filter",
            "crawlers",
        ),
        (
            "action_choose_crawler_state",
            "action_choose_run_state",
            "glue-run-state-filter",
            "glue-crawler-state-filter",
            "jobs",
        ),
    ],
)
async def test_named_filter_switching_settles_on_one_open_filter(
    first_action: str,
    second_action: str,
    open_id: str,
    closed_id: str,
    view: str,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await getattr(page, first_action)()
        await _settle_named_filter(app, closed_id)
        await getattr(page, second_action)()
        opened = await _settle_named_filter(app, open_id)

        assert _open_picker_ids(page) == (open_id,)
        assert vm.active_view == view
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER
        assert app.focused is opened.query_one(OverlayOptionList)


@pytest.mark.asyncio
async def test_switching_named_filters_never_shows_two_open_at_once() -> None:
    """Exclusivity is a synchronous contract, not an eventual one.

    ``PickerOpenIntent.observe`` closes the previously desired picker inside
    ``ContextPicker.open`` with no await in between, so no task can ever
    observe two open. Sampling after every scheduler tick of three round trips
    pins that, so a future change cannot quietly demote it to eventual
    exclusivity after a deferred callback.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        samples: list[tuple[str, ...]] = [_open_picker_ids(page)]

        for _round in range(3):
            for action in ("action_choose_run_state", "action_choose_crawler_state"):
                await getattr(page, action)()
                samples.append(_open_picker_ids(page))
                for _ in range(20):
                    await asyncio.sleep(0)
                    samples.append(_open_picker_ids(page))
                await pilot.pause()
                samples.append(_open_picker_ids(page))

        worst = max(samples, key=len)
        assert len(worst) <= 1, f"two filters open at once: {worst}"
        # Not vacuous: both filters must actually have been observed open, so a
        # regression that simply stops opening them cannot satisfy the bound.
        assert set(samples) == {
            (),
            ("glue-run-state-filter",),
            ("glue-crawler-state-filter",),
        }


@pytest.mark.asyncio
async def test_rapid_named_filter_switches_settle_on_the_last_request() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        # No pause between switches: every deferred projection and
        # reconciliation from the earlier switches is still in flight when the
        # last one runs.
        for _ in range(6):
            await page.action_choose_run_state()
            await page.action_choose_crawler_state()

        crawler_filter = await _settle_named_filter(app, "glue-crawler-state-filter")

        assert _open_picker_ids(page) == ("glue-crawler-state-filter",)
        assert vm.active_view == "crawlers"
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER
        assert app.focused is crawler_filter.query_one(OverlayOptionList)


@pytest.mark.asyncio
async def test_escape_closes_the_open_filter_and_nothing_reopens_it() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await page.action_choose_crawler_state()
        crawler_filter = await _settle_named_filter(app, "glue-crawler-state-filter")

        await pilot.press("escape")
        await wait_until(
            lambda: not _open_picker_ids(page),
            what="escape closed the crawler-state filter",
        )

        # The projections queued by the view load are still draining; none of
        # them may bring the picker back.
        for _ in range(20):
            # Repeated event-delivery barrier checks that queued projections never reopen a dismissed picker.
            await pilot.pause()
            assert _open_picker_ids(page) == ()
        assert page._picker_open_intent.desired is None
        # Focus must come back to the visible trigger, not strand on the
        # overlay the close just hid: the slot guard skips a projection whose
        # target already holds the focus, so a stranded focus would stay
        # stranded.
        assert app.focused is crawler_filter
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_FILTER


@pytest.mark.asyncio
async def test_opening_the_source_picker_closes_an_open_named_filter() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await page.action_choose_crawler_state()
        crawler_filter = await _settle_named_filter(app, "glue-crawler-state-filter")

        source = page.query_one("#glue-source-header-picker", ContextPicker)
        source.open()

        # Exclusivity is synchronous, so the filter is already gone here.
        assert not crawler_filter.is_open
        await wait_until(
            lambda: app.focused is source.query_one(OverlayOptionList),
            what="the source picker's overlay took focus",
        )

        for _ in range(20):
            # Repeated event-delivery barrier checks that queued projections preserve the newer source picker.
            await pilot.pause()
            assert _open_picker_ids(page) == ("glue-source-header-picker",)
        assert page._picker_open_intent.desired is source


@pytest.mark.asyncio
async def test_committing_a_source_change_does_not_reopen_a_stale_filter() -> None:
    """AC4's source-change leg, driven as a real source change.

    ``test_opening_the_source_picker_closes_an_open_named_filter`` covers only
    the first half -- the source picker *opening*. This one commits the change:
    it drives the header's picker with the keyboard until
    ``ServiceSourceHeader.SourceSelected`` actually fires, which is what the
    real app reacts to by rebuilding the page. The named filter must be gone
    and must stay gone while the old page's deferred projections drain.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    other = ServiceSourceContext("analytics-prod", "analytics-prod", "us-west-2")
    app = _GlueApp(vm, source_candidates=(vm.source, other))

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await page.action_choose_crawler_state()
        crawler_filter = await _settle_named_filter(app, "glue-crawler-state-filter")
        assert crawler_filter.is_open

        source_picker = page.query_one("#glue-source-header-picker", ContextPicker)
        await focus_and_settle(source_picker)
        await pilot.press("enter", "down", "enter")
        await wait_until(
            lambda: bool(app.source_selections),
            what="the source header committed a new source",
        )

        assert app.source_selections == [("analytics-prod", "us-west-2")]
        # Every projection and reconciliation queued by the filter switch and
        # by the source change is still draining; none may reopen the filter.
        for _ in range(20):
            # Repeated event-delivery barrier checks that source-change callbacks never reopen the old filter.
            await pilot.pause()
            assert not crawler_filter.is_open
        assert page._picker_open_intent.desired is None


@pytest.mark.asyncio
async def test_a_satisfied_slot_projection_does_not_pull_focus_out_of_its_target() -> None:
    """The guard is deliberately wider than the picker case that motivated it.

    ``focus_rests_within`` skips the projection for *any* slot target that
    already contains the focus, not just an open ``ContextPicker``. That
    breadth is the point: a slot target that is a container -- the two
    ``ServiceSourceHeader`` cases, and any ``ContextPicker`` whose overlay
    holds the focus -- would otherwise have focus yanked from its focused
    descendant up to the container itself, which is a focus regression on its
    own terms, picker or no picker. Pinned here with the picker CLOSED, so
    nothing about dismissal is involved.

    (The detail ``VerticalScroll`` targets contain no focusable descendants in
    any Glue view today, so they are not a live case -- only a shape the guard
    would cover if one gained a focusable child.)
    """
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        header = page.query_one("#glue-source-header", ServiceSourceHeader)
        inner = page.query_one("#glue-source-header-picker", ContextPicker)

        await focus_and_settle(inner)
        assert not inner.is_open
        assert app.focused is inner

        page.project_focus_slot(FocusSlot.GLUE_SOURCE)
        # Drain projection events before asserting focus was not pulled from the inner source picker.
        await pilot.pause()

        assert app.focused is inner, "projection pulled focus up to the container"
        assert app.focused is not header
        # The slot is still recorded as current -- it is satisfied, not absent.
        assert app.focus_coordinator.focused_slot is FocusSlot.GLUE_SOURCE


@pytest.mark.asyncio
async def test_a_loading_overlay_still_counts_as_holding_the_focus() -> None:
    """Why the guard reads `screen.focused`, not `app.focused`.

    `App.focused` returns None when the focused widget is `loading`
    (textual/app.py:1299-1302). Reading it there would hand the guard a None,
    the guard would report "focus is elsewhere", and the projection would fire
    the very `set_focus` it exists to suppress -- closing the picker and
    reintroducing #235 the moment anything sets `loading` on a focused widget.
    `is_on_active_screen` has already established this page's screen is the
    active one, so `screen.focused` is both available and exact.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await page.action_choose_crawler_state()
        picker = await _settle_named_filter(app, "glue-crawler-state-filter")
        overlay = picker.query_one(OverlayOptionList)

        overlay.loading = True
        await wait_until(
            lambda: overlay.loading and app.screen.focused is overlay and app.focused is None,
            what="loading overlay became masked from app focus",
        )
        assert app.screen.focused is overlay
        assert app.focused is None, "textual is expected to mask a loading widget here"

        page.project_focus_slot(FocusSlot.GLUE_FILTER)
        # Drain projection events before asserting the masked overlay was not closed.
        await pilot.pause()

        assert picker.is_open
        assert app.screen.focused is overlay


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["catalog", "jobs", "crawlers"])
async def test_no_focus_slot_target_is_an_ancestor_of_another(view: str) -> None:
    """The precondition that makes the guard's "skip" lossless.

    `_project_focus_slot` records the slot on the coordinator and then skips
    the `set_focus` when focus already rests inside the target. That split is
    only safe while no slot's target is an ancestor of another slot's target:
    if slot A's target contained slot B's target, projecting A while focus sat
    on B would record A in the view model, skip the focus move, and leave focus
    physically in B -- with no `DescendantFocus` to correct it, because focus
    never moved. `focused_slot` would then be a durable lie.

    The shape is one edit away, since `FocusSlot` already pairs container slots
    with inner controls, so it is asserted rather than assumed.
    """
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view(view)
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        targets = page._focus_targets()
        assert len(targets) > 1

        for slot_a, target_a in targets:
            for slot_b, target_b in targets:
                if target_a is target_b:
                    continue
                assert target_a not in target_b.ancestors_with_self, (
                    f"{slot_a} target is an ancestor of {slot_b} target in view {view!r}; "
                    "the skip in _project_focus_slot would strand focus"
                )


@pytest.mark.asyncio
async def test_teardown_with_an_open_filter_clears_the_picker_intent() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_choose_crawler_state()
        await _settle_named_filter(app, "glue-crawler-state-filter")
        epoch_before = page._picker_open_intent.epoch

    assert page._picker_open_intent.desired is None
    assert page._picker_open_intent.epoch > epoch_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reverse", "expected_id"),
    [(False, "glue-view-tabs"), (True, "glue-source-header")],
)
async def test_tab_cycle_closes_departed_filter_picker(
    reverse: bool,
    expected_id: str,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view("jobs")
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_choose_run_state()
        await pilot.pause()
        picker = app.query_one("#glue-run-state-filter", ContextPicker)
        assert picker.is_open

        page.cycle_focus(reverse=reverse)
        await wait_until(
            lambda: (
                not picker.is_open and app.focused is not None and app.focused.id == expected_id
            ),
            what="Glue pane cycle closed the filter and focused its destination",
        )

        assert not picker.is_open
        assert app.focused is not None
        assert app.focused.id == expected_id


@pytest.mark.asyncio
async def test_clicking_tab_switches_the_active_view() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#glue-tab-jobs")
        await wait_until(
            lambda: vm.active_view == "jobs" and app.query_one(GlueJobsView).display,
            what="clicked Glue jobs tab rendered jobs",
        )

        assert vm.active_view == "jobs"
        assert app.query_one(GlueJobsView).display


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["enter", "space"])
async def test_focused_tab_activates_with_keyboard(key: str) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        page._maybe_focus_active()  # type: ignore[attr-defined]
        await pilot.pause()
        tab = app.query_one("#glue-view-tabs", ServiceTabStrip)
        await focus_and_settle(tab)
        await wait_until(
            lambda: tab.has_focus,
            what="Glue view tab strip took focus",
        )
        assert tab.has_focus
        tab._highlighted = "jobs"

        await pilot.press(key)
        await wait_until(
            lambda: vm.active_view == "jobs" and app.query_one(GlueJobsView).display,
            what="keyboard Glue tab activation rendered jobs",
        )

        assert vm.active_view == "jobs"
        assert app.query_one(GlueJobsView).display


@pytest.mark.asyncio
async def test_deferred_focus_projection_ignores_empty_teardown_ring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        monkeypatch.setattr(page, "_focus_targets", lambda: ())

        page._maybe_focus_active(FocusSlot.NAV_MENU)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_deferred_focus_projection_skips_target_collection_during_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        nav = app.query_one("#nav-menu", NavMenu)
        nav.focus()
        await pilot.pause()
        await _prune_database_option_list(page)
        executions: list[FocusSlot | None] = []
        original_deferred_projection = page._deferred_maybe_focus_active  # type: ignore[attr-defined]

        def tracked_deferred_projection(reference: FocusSlot | None = None) -> None:
            executions.append(reference)
            original_deferred_projection(reference)

        monkeypatch.setattr(
            page,
            "_deferred_maybe_focus_active",
            tracked_deferred_projection,
        )
        app.focus_coordinator.set_focused_slot(FocusSlot.GLUE_ICEBERG_TIME_TRAVEL)
        page._on_child_vm_changed(  # type: ignore[attr-defined]
            frozenset((FocusSlot.GLUE_ICEBERG_TIME_TRAVEL,)),
            "selected_snapshot_id",
        )
        removal = app.screen.remove_children(GluePage)
        assert not page.display

        await removal
        # The projection is deferred, so one `pilot.pause()` is not a wait for it
        # -- it yields a single scheduler cycle. This assertion saw `[]` on a
        # Windows leg for that reason. Wait for the deferral to run, then assert
        # what it was called with.
        await wait_until(
            lambda: bool(executions),
            what="the deferred focus projection to run",
        )

        assert executions == [FocusSlot.GLUE_ICEBERG_TIME_TRAVEL]


@pytest.mark.asyncio
async def test_synchronous_view_projection_surfaces_missing_focus_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        def missing_focus_targets() -> tuple[tuple[FocusSlot, object], ...]:
            raise NoMatches("live focus ring defect")

        with monkeypatch.context() as patch:
            patch.setattr(page, "_focus_targets", missing_focus_targets)
            with pytest.raises(NoMatches, match="live focus ring defect"):
                await page.action_select_view("jobs")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "missing_selector"),
    [
        ("_sync_view", "#glue-jobs-view"),
        ("_sync_context", "#glue-run-state-filter"),
    ],
)
async def test_live_glue_sync_surfaces_missing_widget(
    method_name: str,
    missing_selector: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        query_one = page.query_one

        def missing_widget(selector: str, *args: object, **kwargs: object) -> object:
            if selector == missing_selector:
                raise NoMatches(f"live missing widget: {selector}")
            return query_one(selector, *args, **kwargs)

        monkeypatch.setattr(page, "query_one", missing_widget)
        with pytest.raises(NoMatches, match="live missing widget"):
            getattr(page, method_name)()


@pytest.mark.asyncio
async def test_live_glue_view_sync_surfaces_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        def broken_query(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("live glue sync defect")

        monkeypatch.setattr(page, "query_one", broken_query)
        with pytest.raises(RuntimeError, match="live glue sync defect"):
            page._sync_view()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_glue_sync_is_safe_during_page_teardown() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        # AWAIT the removal before driving the sync. Without this the widget is
        # merely display=False with its DOM fully intact, so
        # ``_focus_projection_available`` returns early on ``display`` alone and
        # the ``is_attached`` clause -- the one that matters during a real
        # teardown -- is never exercised. Forcing that helper to True used to
        # leave this test green, i.e. the queries below could not have raised.
        await app.screen.remove_children(GluePage)
        assert not page.is_attached

        page._sync_view()  # type: ignore[attr-defined]
        page._sync_context()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_live_glue_picker_open_surfaces_missing_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        query_one = page.query_one

        def missing_picker(selector: str, *args: object, **kwargs: object) -> object:
            if selector == "#glue-run-state-filter":
                raise NoMatches("live missing Glue picker")
            return query_one(selector, *args, **kwargs)

        monkeypatch.setattr(page, "query_one", missing_picker)
        with pytest.raises(NoMatches, match="live missing Glue picker"):
            page._focus_and_open_picker(  # type: ignore[attr-defined]
                FocusSlot.GLUE_FILTER,
                "#glue-run-state-filter",
            )


@pytest.mark.asyncio
async def test_detached_glue_picker_open_is_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        removal = app.screen.remove_children(GluePage)
        assert not page.display

        def unexpected_query(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("detached Glue page queried its picker")

        monkeypatch.setattr(page, "query_one", unexpected_query)
        page._focus_and_open_picker(  # type: ignore[attr-defined]
            FocusSlot.GLUE_FILTER,
            "#glue-run-state-filter",
        )
        await removal


@pytest.mark.asyncio
async def test_focus_cycle_skips_target_collection_during_page_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        nav = app.query_one("#nav-menu", NavMenu)
        nav.focus()
        await pilot.pause()
        await _prune_database_option_list(page)
        focused = app.focused
        focused_slot = app.focus_coordinator.focused_slot
        cycle_calls: list[bool] = []
        original_cycle_focus = page.cycle_focus

        def tracked_cycle_focus(*, reverse: bool) -> None:
            cycle_calls.append(reverse)
            original_cycle_focus(reverse=reverse)

        monkeypatch.setattr(page, "cycle_focus", tracked_cycle_focus)
        monkeypatch.setattr(app, "_glue_page", lambda: page, raising=False)
        removal = app.screen.remove_children(GluePage)
        assert not page.display

        AwsTuiApp._cycle_focus(app, reverse=False)  # type: ignore[arg-type]

        assert app.focused is focused
        assert app.focus_coordinator.focused_slot is focused_slot
        assert cycle_calls == [False]
        await removal


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["descendant_focus", "direct_projection"])
async def test_focus_entry_points_skip_target_collection_during_page_pruning(
    entry_point: str,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        nav = app.query_one("#nav-menu", NavMenu)
        nav.focus()
        await pilot.pause()
        await _prune_database_option_list(page)
        focused = app.focused
        assert focused is not None
        focused_slot = app.focus_coordinator.focused_slot
        removal = app.screen.remove_children(GluePage)
        assert not page.display

        if entry_point == "descendant_focus":
            page._sync_focused_widget(focused)  # type: ignore[attr-defined]
        else:
            page.project_focus_slot(FocusSlot.GLUE_PRIMARY)

        assert app.focused is focused
        assert app.focus_coordinator.focused_slot is focused_slot
        await removal


@pytest.mark.asyncio
async def test_refresh_action_refreshes_only_the_active_view() -> None:
    vm, fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        before = len(fake.database_tokens)
        page.query_one(GlueCatalogView).query_one(OptionList).focus()
        await page.action_refresh_active()
        await drain_workers(app)

        assert len(fake.database_tokens) == before + 1
        assert fake.job_tokens == []
        assert fake.crawler_requests == []


@pytest.mark.asyncio
async def test_list_placeholder_preserves_semantic_state_classes() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        pane = app.query_one("#glue-databases-pane", ResourceListPane)
        options = pane.option_list

        pane.replace(
            (),
            selected_id=None,
            state=PaneState.FORBIDDEN,
            error_text="permission denied",
            has_more=False,
        )
        assert options.has_class("-warning")
        assert not options.has_class("-error")

        pane.replace(
            (),
            selected_id=None,
            state=PaneState.ERROR,
            error_text="request failed",
            has_more=False,
        )
        assert options.has_class("-error")
        assert not options.has_class("-warning")


@pytest.mark.asyncio
async def test_detail_pane_has_one_useful_scroll_focus_target() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        detail = app.query_one("#glue-table-detail-pane", DetailRows)
        scroll = detail.query_one(VerticalScroll)
        detail_targets = [widget for widget in app.screen.focus_chain if widget in (detail, scroll)]

        assert detail_targets == [scroll]


@pytest.mark.asyncio
async def test_aws_controlled_text_is_rendered_without_markup() -> None:
    fake = InMemoryGlue()
    fake.add_table("analytics[prod]", "events[/bold]")
    vm, _fake = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        lists = list(app.query(".glue-option-list").results(OptionList))
        assert lists
        assert all(not option_list._markup for option_list in lists)  # type: ignore[attr-defined]
        rendered = app.export_screenshot()
        assert "analytics[prod]" in rendered
        assert "events[/bold]" in rendered


@pytest.mark.asyncio
async def test_resource_lists_keep_each_option_on_one_visual_row_at_narrow_width() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        options = app.query_one("#glue-tables-pane-options", OptionList)
        assert str(options.styles.text_wrap) == "nowrap"
        assert str(options.styles.text_overflow) == "ellipsis"


@pytest.mark.asyncio
async def test_jobs_and_crawlers_use_context_picker_filters() -> None:
    vm, fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_select_view("jobs")
        await pilot.pause()
        run_filter = page.query_one("#glue-run-state-filter", ContextPicker)
        run_filter._commit("RUNNING")  # type: ignore[attr-defined]
        await wait_until(
            lambda: (
                vm.jobs.run_state_filter == frozenset({"RUNNING"})
                and fake.run_requests[-1] == ("nightly", None, ("RUNNING",))
            ),
            what="committed Glue run filter issued its filtered request",
        )
        assert vm.jobs.run_state_filter == frozenset({"RUNNING"})
        assert fake.run_requests[-1] == ("nightly", None, ("RUNNING",))

        await page.action_select_view("crawlers")
        await pilot.pause()
        crawler_filter = page.query_one("#glue-crawler-state-filter", ContextPicker)
        crawler_filter._commit("RUNNING")  # type: ignore[attr-defined]
        await wait_until(
            lambda: (
                vm.crawlers.state_filter == "RUNNING"
                and fake.crawler_requests[-1] == (None, "RUNNING")
            ),
            what="committed Glue crawler filter issued its filtered request",
        )
        assert vm.crawlers.state_filter == "RUNNING"
        assert fake.crawler_requests[-1] == (None, "RUNNING")


@pytest.mark.asyncio
async def test_run_highlight_routes_through_page_selection_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view("jobs")
    selected = vm.jobs.selected_run_id
    calls: list[str] = []

    def select_job_run(run_id: str) -> None:
        calls.append(run_id)

    monkeypatch.setattr(vm, "select_job_run", select_job_run)
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        runs = app.query_one("#glue-runs-pane", ResourceListPane)
        runs.option_list.highlighted = 1
        await pilot.pause()

    assert calls == ["jr-2"]
    assert vm.jobs.selected_run_id == selected


@pytest.mark.asyncio
async def test_run_highlight_cannot_change_selection_after_shutdown() -> None:
    vm, _fake = _build_vm()
    await vm.setup()
    await vm.select_view("jobs")
    selected = vm.jobs.selected_run_id
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        await vm.shutdown()
        runs = app.query_one("#glue-runs-pane", ResourceListPane)
        runs.option_list.highlighted = 1
        await pilot.pause()

    assert vm.jobs.selected_run_id == selected


@pytest.mark.asyncio
async def test_selected_job_detail_is_retained_when_the_job_has_no_runs() -> None:
    fake = InMemoryGlue()
    fake.add_job("idle-job")
    vm, _fake = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_select_view("jobs")
        await pilot.pause()

        detail = app.query_one("#glue-job-detail-pane", DetailRows)
        runs = app.query_one("#glue-runs-pane", ResourceListPane)
        detail_text = " ".join(str(static.render()) for static in detail.query(".glue-detail-row"))
        run_placeholder = runs.option_list.get_option_at_index(0)

        assert "Job             idle-job" in detail_text
        assert "Role            GlueRole" in detail_text
        assert run_placeholder.id == PLACEHOLDER_OPTION_ID
        assert str(run_placeholder.prompt) == "no runs"


@pytest.mark.asyncio
async def test_selected_job_detail_is_retained_when_filter_has_no_matching_runs() -> None:
    fake = InMemoryGlue()
    fake.add_run("nightly", "jr-1", "SUCCEEDED")
    vm, _fake = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_select_view("jobs")
        await pilot.pause()
        jobs = page.query_one(GlueJobsView)
        page.query_one("#glue-run-state-filter", ContextPicker)._commit(  # type: ignore[attr-defined]
            "FAILED"
        )
        await pilot.pause()
        await jobs.workers.wait_for_complete()
        await pilot.pause()

        detail = app.query_one("#glue-job-detail-pane", DetailRows)
        runs = app.query_one("#glue-runs-pane", ResourceListPane)
        detail_text = " ".join(str(static.render()) for static in detail.query(".glue-detail-row"))
        run_placeholder = runs.option_list.get_option_at_index(0)

        assert "Job             nightly" in detail_text
        assert "Script          s3://scripts/nightly.py" in detail_text
        assert run_placeholder.id == PLACEHOLDER_OPTION_ID
        assert str(run_placeholder.prompt) == "no runs"


@pytest.mark.asyncio
async def test_selected_job_detail_is_retained_when_its_runs_fail_to_load() -> None:
    """A failed run listing replaced the loaded job definition with the runs error.

    The runs pane shows the error; the detail pane keeps the job it already has.
    """
    from aws_tui.domain.filesystem import PermissionDeniedError

    class _RunsDenied(InMemoryGlue):
        async def list_job_runs_page(self, job_name, **kwargs):  # type: ignore[no-untyped-def]
            raise PermissionDeniedError("glue:GetJobRuns denied")

    fake = _RunsDenied()
    fake.add_job("nightly")
    vm, _fake = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_select_view("jobs")
        await drain_workers(app)
        runs = app.query_one("#glue-runs-pane", ResourceListPane)
        await wait_until(
            lambda: (
                vm.jobs.runs_error_text is not None
                and runs.option_list.option_count == 1
                and "denied" in str(runs.option_list.get_option_at_index(0).prompt)
            ),
            what="runs error shown in the runs pane",
        )
        detail = app.query_one("#glue-job-detail-pane", DetailRows)
        # The children that a replace removes leave the DOM after it returns.
        await wait_until(
            lambda: (
                bool(detail.query(".glue-detail-row"))
                != bool(detail.query(".glue-detail-placeholder"))
            ),
            what="detail pane settled",
        )
        detail_text = " ".join(str(static.render()) for static in detail.query(".glue-detail-row"))

        assert vm.jobs.selected_job_name == "nightly"
        assert "Job             nightly" in detail_text
        assert "Role            GlueRole" in detail_text
        assert not detail.query(".glue-detail-placeholder")


@pytest.mark.asyncio
async def test_view_refresh_is_safe_when_only_the_inner_option_list_is_gone() -> None:
    """A pane can outlive its own OptionList during teardown.

    `ResourceListPane.replace` calls `query_one(OptionList)`, so guarding only
    the top-level pane lookups leaves `NoMatches` free to escape from the
    `.replace(...)` calls into the Textual message pump — which takes the app
    down. `glue/catalog_view` and `athena/history_view` already double-guard for
    this reason; crawlers, jobs and the Athena saved view did not.
    """
    from textual.widgets import OptionList

    from aws_tui.ui.widgets.glue.crawlers_view import GlueCrawlersView
    from aws_tui.ui.widgets.glue.jobs_view import GlueJobsView

    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        for view_type in (GlueCrawlersView, GlueJobsView):
            view = page.query_one(view_type)
            for option_list in list(view.query(OptionList)):
                await option_list.remove()
            await pilot.pause()

            # The panes themselves are still mounted; only their inner
            # OptionLists are gone. This is the exact partial-teardown shape.
            view._refresh_all()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_load_more_action_pages_the_focused_runs_list() -> None:
    fake = seeded_glue()
    fake.run_page_size = 1
    vm, _ = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_select_view("jobs")
        await drain_workers(app)
        await vm.jobs.select_job("nightly")
        await drain_workers(app)
        assert len(vm.jobs.runs) == 1
        assert vm.jobs.has_more_runs

        await focus_and_settle(page.query_one("#glue-runs-pane", ResourceListPane).option_list)
        await wait_until(
            lambda: (
                page.query_one("#glue-runs-pane", ResourceListPane).option_list.has_focus
                and page.can_load_more()
            ),
            what="focused Glue runs pager became available",
        )
        assert page.can_load_more()
        await page.action_load_more()
        await drain_workers(app)

        assert len(vm.jobs.runs) == 2
        assert not vm.jobs.has_more_runs
        assert not page.can_load_more()


@pytest.mark.asyncio
async def test_load_more_action_falls_back_to_the_list_with_another_page() -> None:
    fake = seeded_glue()
    fake.table_page_size = 1
    vm, _ = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await vm.select_database("analytics")
        await drain_workers(app)
        assert len(vm.catalog.tables) == 1
        app.set_focus(None)
        # Drain focus-clear events before exercising the no-focus pager fallback.
        await pilot.pause()

        assert page.can_load_more()
        await page.action_load_more()
        await drain_workers(app)
        assert len(vm.catalog.tables) == 2


@pytest.mark.asyncio
async def test_load_more_action_targets_the_focused_iceberg_pager_not_partitions() -> None:
    """The detail region composes DetailRows AND GlueIcebergView (see
    GlueCatalogView.compose), so an Iceberg tab/control focused there must
    route to the Iceberg pager, not fall through to catalog partitions --
    even when partitions also have another page available.
    """
    fake = seeded_glue()
    ref = fake.tables["analytics"][0].ref
    fake.table_details[ref] = replace(
        fake.table_details[ref],
        table_format=TableFormat.ICEBERG,
    )
    fake.partition_page_size = 1
    inspector = RecordingInspector()
    hub: MessageHub[Message] = MessageHub()
    vm = GluePageVM(
        client=fake,
        iceberg_inspector=inspector,
        connection=Connection(
            name="analytics-dev",
            kind="aws",
            region="us-east-1",
            source="test",
            profile="analytics-dev",
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    vm.catalog.iceberg._page_size = 1  # type: ignore[attr-defined]
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        assert await vm.catalog.iceberg.select_view("snapshots")
        await wait_until(
            lambda: not page.query_one("#glue-iceberg-more").disabled,
            what="Iceberg snapshot pager rendered enabled",
        )
        assert len(vm.catalog.iceberg.snapshots) == 1
        assert vm.catalog.iceberg.has_more
        # Partitions also have a second page here -- on purpose. Without the
        # fix, focus anywhere under #glue-table-detail-region (which is what
        # an Iceberg tab is) always resolved to "partitions".
        assert vm.catalog.has_more_partitions
        partitions_before = len(vm.catalog.partitions)

        await focus_and_settle(page.query_one("#glue-iceberg-tab-snapshots"))
        await wait_until(
            lambda: (
                page.query_one("#glue-iceberg-tab-snapshots").has_focus and page.can_load_more()
            ),
            what="focused snapshot tab selected the Iceberg pager",
        )
        assert page.can_load_more()
        await page.action_load_more()
        await drain_workers(app)

        assert len(vm.catalog.iceberg.snapshots) == 2
        assert len(vm.catalog.partitions) == partitions_before


@pytest.mark.asyncio
async def test_load_more_action_targets_peek_when_it_is_the_active_iceberg_tab() -> None:
    """I2: with Peek the active Iceberg tab, `l` / the palette's load-more
    must reach ``preview.load_more`` -- a real second DuckDB query -- not
    the METADATA pager's ``load_more``/``has_more``. Both share one focused
    container (``#glue-iceberg-view``) and one DataTable id, so only
    ``GlueIcebergView.preview_active`` can tell them apart; before the fix,
    `l` always widened the metadata pane's local window even while a wholly
    different, HIDDEN pane was on screen.
    """
    fake = seeded_glue()
    ref = fake.tables["analytics"][0].ref
    fake.table_details[ref] = replace(
        fake.table_details[ref],
        table_format=TableFormat.ICEBERG,
    )
    inspector = RecordingInspector()
    port = InMemoryDuckDb(columns=("id",), rows=tuple((str(i),) for i in range(100)))
    hub: MessageHub[Message] = MessageHub()
    vm = GluePageVM(
        client=fake,
        iceberg_inspector=inspector,
        connection=Connection(
            name="analytics-dev",
            kind="aws",
            region="us-east-1",
            source="test",
            profile="analytics-dev",
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        duckdb_port=port,
    )
    vm.construct()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await pilot.click("#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await wait_until(
            lambda: not page.query_one("#glue-iceberg-more").disabled,
            what="Peek load-more control rendered enabled",
        )
        assert len(port.queries) == 1
        assert vm.catalog.iceberg.preview.has_more

        # METADATA snapshots were never touched by any of this -- proves the
        # route never fell through to the Athena-backed pager.
        assert inspector.calls == []

        await focus_and_settle(page.query_one("#glue-iceberg-more"))
        await wait_until(
            lambda: page.query_one("#glue-iceberg-more").has_focus and page.can_load_more(),
            what="focused Peek control selected preview paging",
        )
        assert page.can_load_more()
        await page.action_load_more()
        await wait_until(
            lambda: len(port.queries) == 2,
            what="load-more issued a second DuckDB query",
        )
        await drain_workers(app)

        assert port.queries[1][0].endswith("LIMIT 1000")
        assert inspector.calls == []


@pytest.mark.asyncio
async def test_load_more_action_does_nothing_when_peek_is_at_its_ceiling() -> None:
    """I2's other half: with Peek active and ``has_more`` already False --
    a short page, the same condition reached for real once the row-limit
    steps run out at 10000 -- `l` must issue no query at all, and must not
    fall through to the METADATA pager either.
    """
    fake = seeded_glue()
    ref = fake.tables["analytics"][0].ref
    fake.table_details[ref] = replace(
        fake.table_details[ref],
        table_format=TableFormat.ICEBERG,
    )
    inspector = RecordingInspector()
    # Fewer rows than the limit: has_more is False, exactly like a real
    # engine that has genuinely run out of rows to return.
    port = InMemoryDuckDb(columns=("id",), rows=(("1",),))
    hub: MessageHub[Message] = MessageHub()
    vm = GluePageVM(
        client=fake,
        iceberg_inspector=inspector,
        connection=Connection(
            name="analytics-dev",
            kind="aws",
            region="us-east-1",
            source="test",
            profile="analytics-dev",
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        duckdb_port=port,
    )
    vm.construct()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)

        await pilot.click("#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await wait_until(
            lambda: page.query_one("#glue-iceberg-more").disabled,
            what="exhausted Peek load-more control rendered disabled",
        )
        assert len(port.queries) == 1
        assert not vm.catalog.iceberg.preview.has_more

        page.query_one("#glue-iceberg-more").focus()
        # Drain the focus attempt on the disabled control before asserting paging stays unavailable.
        await pilot.pause()
        assert not page.can_load_more()
        await page.action_load_more()
        await drain_workers(app)
        # Drain the no-op load-more path before checking it issued no additional queries.
        await pilot.pause()

        assert len(port.queries) == 1
        assert inspector.calls == []


@pytest.mark.asyncio
async def test_clicking_a_more_available_footer_loads_the_next_page() -> None:
    fake = seeded_glue()
    fake.crawler_page_size = 1
    vm, _ = _build_vm(fake)
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await page.action_select_view("crawlers")
        await drain_workers(app)
        await pilot.pause()
        await wait_until(
            lambda: (
                len(vm.crawlers.crawlers) == 1
                and "more available"
                in str(page.query_one("#glue-crawlers-pane .glue-list-footer", Static).content)
            ),
            what="crawler first page rendered its more-available footer",
        )
        assert len(vm.crawlers.crawlers) == 1

        footer = page.query_one("#glue-crawlers-pane .glue-list-footer", Static)
        assert "more available" in str(footer.content)
        await pilot.click(footer)
        await drain_workers(app)
        await pilot.pause()
        await wait_until(
            lambda: len(vm.crawlers.crawlers) == 2 and "more available" not in str(footer.content),
            what="crawler next page rendered its exhausted footer",
        )

        assert len(vm.crawlers.crawlers) == 2
        assert "more available" not in str(footer.content)


@pytest.mark.asyncio
async def test_load_more_action_routes_peek_through_the_widgets_own_worker_group() -> None:
    """One owner for preview scans, so they serialize against each other.

    The page used to start its own worker in ``glue-load-more`` on the page node
    while the Iceberg widget's ↓ button started one in ``glue-iceberg-preview``
    on the widget node. Textual's ``exclusive=True`` only cancels within the same
    node AND group, so neither cancelled the other: both scans ran, each bumping
    the row limit a step and each reaching the port's single connection.
    """
    fake = seeded_glue()
    ref = fake.tables["analytics"][0].ref
    fake.table_details[ref] = replace(fake.table_details[ref], table_format=TableFormat.ICEBERG)
    port = InMemoryDuckDb(columns=("id",), rows=tuple((str(i),) for i in range(100)))
    hub: MessageHub[Message] = MessageHub()
    vm = GluePageVM(
        client=fake,
        iceberg_inspector=RecordingInspector(),
        connection=Connection(
            name="analytics-dev",
            kind="aws",
            region="us-east-1",
            source="test",
            profile="analytics-dev",
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        duckdb_port=port,
    )
    vm.construct()
    await vm.setup()
    app = _GlueApp(vm)

    async with app.run_test() as pilot:
        await pilot.pause()
        page = app.query_one(GluePage)
        await pilot.click("#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await wait_until(
            lambda: (
                vm.catalog.iceberg.preview.has_more
                and not page.query_one("#glue-iceberg-more").disabled
            ),
            what="Peek initial page rendered its enabled pager",
        )
        assert vm.catalog.iceberg.preview.has_more

        view = app.query_one(GlueIcebergView)
        routed: list[bool] = []
        delegate = view.request_preview_load_more

        def _record() -> None:
            routed.append(True)
            delegate()

        view.request_preview_load_more = _record  # type: ignore[method-assign]
        page.query_one("#glue-iceberg-more").focus()
        await pilot.pause()

        await page.action_load_more()

        # The page dispatches the route, so this is async -- what matters is that
        # the widget is what ultimately starts the scan.
        await wait_until(
            lambda: routed == [True],
            what="the page to route load-more to the Iceberg widget",
        )
        await wait_until(
            lambda: len(port.queries) == 2, what="load-more issued a second DuckDB query"
        )
        await drain_workers(app)
        # Exactly one extra scan, at exactly one step up: no double bump.
        assert len(port.queries) == 2
        assert port.queries[1][0].endswith("LIMIT 1000")


def test_a_partial_statistics_row_names_the_shortfall_beside_the_count() -> None:
    """The statistics row showed only the count, so partial rows read as the whole set."""
    from aws_tui.ui.widgets.glue.catalog_view import _supplement_value
    from aws_tui.vm.file_manager.pane_vm import PaneState

    row = _supplement_value(
        "Statistics",
        "2",
        state=PaneState.IDLE,
        error_text=None,
        note="1 of 3 columns could not be loaded",
    )

    assert row.value == "2 (incomplete: 1 of 3 columns could not be loaded)"

    complete = _supplement_value("Statistics", "3", state=PaneState.IDLE, error_text=None)
    assert complete.value == "3"


def test_the_statistics_detail_row_carries_the_incomplete_note_from_the_view_model() -> None:
    """The row helper was tested alone, so nothing proved the view model's note reached the row.

    This calls the view's detail builder with a view model that holds a partial result.
    """
    from types import SimpleNamespace

    from aws_tui.ui.widgets.glue.catalog_view import GlueCatalogView
    from aws_tui.vm.file_manager.pane_vm import PaneState

    summary = SimpleNamespace(
        ref=SimpleNamespace(database_name="analytics", table_name="events"),
        table_type=None,
        owner=None,
        updated_at=None,
    )
    detail = SimpleNamespace(
        summary=summary,
        table_format=SimpleNamespace(value="iceberg"),
        classification=None,
        storage=SimpleNamespace(location=None),
        columns=(),
    )
    vm = SimpleNamespace(
        table_detail=detail,
        partitions=(),
        partition_limit_reached=False,
        has_more_partitions=False,
        partitions_state=PaneState.EMPTY,
        partitions_error_text=None,
        column_statistics=(),
        statistics_state=PaneState.IDLE,
        statistics_error_text=None,
        statistics_incomplete_text="1 of 2 columns could not be loaded",
    )

    rows = GlueCatalogView._detail_values(SimpleNamespace(_vm=vm))

    [statistics] = [row for row in rows if row.key == "Statistics"]
    assert "incomplete: 1 of 2 columns could not be loaded" in statistics.value


@pytest.mark.asyncio
async def test_glue_page_follows_its_view_model_not_the_hub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page binds to ``GluePageVM.on_property_changed``, not to the shared hub.

    A hub message the view model did not raise must not move the page; the view
    model's own change must.
    """
    from vmx import PropertyChangedMessage

    vm, _fake = _build_vm()
    await vm.setup()
    app = _GlueApp(vm)
    async with app.run_test() as pilot:
        await drain_workers(app)
        await pilot.pause()
        page = app.query_one(GluePage)
        synced: list[str] = []
        monkeypatch.setattr(page, "_sync_view", lambda: synced.append(vm.active_view))

        vm.hub.send(PropertyChangedMessage.create(vm, vm.name, "active_view"))
        await pilot.pause()
        assert synced == [], "the page still filters the shared hub"

        await vm.select_view("jobs")
        await wait_until(lambda: synced == ["jobs"], what="page synced from its view model")
