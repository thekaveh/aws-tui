import pytest
from textual.app import App
from textual.widgets import OptionList, Static

from aws_tui.domain.scoped_overview import OverviewEntry, OverviewPage, WatchScope
from aws_tui.infra.connection_resolver import Connection
from aws_tui.ui.widgets.scoped_overview_modal import ScopedOverviewModal
from aws_tui.vm.scoped_overview_vm import ScopedOverviewVM
from tests.helpers import wait_until


class OverviewApp(App):
    def __init__(self, vm, watch):
        super().__init__()
        self.vm, self.current_watch, self.selected = vm, watch, None

    def on_mount(self):
        self.push_screen(ScopedOverviewModal(self.vm, add_current=self.current_watch), self.chosen)

    def chosen(self, entry):
        self.selected = entry


async def focus(app, pilot, identity):
    for _ in range(15):
        if app.focused is not None and app.focused.id == identity:
            return
        await pilot.press("tab")
    raise AssertionError(f"Could not reach {identity}")


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_keyboard_explicit_add_manual_refresh_and_exact_open(size):
    calls = []
    watch = WatchScope("athena", "dev", "eu-west-1", "chosen")
    entry = OverviewEntry(watch, "run-1", "FAILED", error_summary="native structured failure")

    async def read(scope):
        calls.append(scope)
        return OverviewPage((entry,), "First page only; more available")

    async def current():
        return True

    vm = ScopedOverviewVM(
        connection=Connection("dev", "aws", "eu-west-1", "config", profile="dev"),
        read=read,
        source_is_current=current,
    )
    app = OverviewApp(vm, watch)
    try:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            assert calls == []
            assert "No watched scopes" in str(
                app.screen.query_one("#overview-status", Static).render()
            )
            await focus(app, pilot, "overview-add")
            await pilot.press("enter")
            assert len(vm.sections) == 1
            assert calls == []
            await focus(app, pilot, "overview-refresh")
            await pilot.press("enter")
            await wait_until(lambda: vm.sections[0].state == "ready", what="manual refresh")
            assert calls == [watch]
            await focus(app, pilot, "overview-list")
            await pilot.press("down")
            listing = app.screen.query_one(OptionList)
            assert listing.highlighted == 1
            assert "native structured failure" in str(
                app.screen.query_one("#overview-details", Static).render()
            )
            await pilot.press("enter")
            await wait_until(lambda: app.selected is entry, what="exact overview entry selected")
            assert calls == [watch]
    finally:
        await vm.shutdown()


@pytest.mark.parametrize("kind", ["local", "s3-compatible"])
async def test_non_aws_session_does_not_claim_default_aws_authentication(kind):
    async def read(scope):
        return OverviewPage(())

    async def current():
        return True

    vm = ScopedOverviewVM(
        connection=Connection("session", kind, "local", "session"),
        read=read,
        source_is_current=current,
    )
    app = OverviewApp(vm, WatchScope("transfers", "session", "local", ""))
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            label = str(app.screen.query_one("#overview-identity", Static).render())
            assert "Profile: not applicable" in label
            assert "AWS chain" not in label
    finally:
        await vm.shutdown()


def test_section_lookup_for_a_removed_scope_returns_none() -> None:
    """A highlight for a scope removed since its rows were built raised StopIteration in a handler."""
    from types import SimpleNamespace

    from aws_tui.ui.widgets.scoped_overview_modal import ScopedOverviewModal

    modal = object.__new__(ScopedOverviewModal)
    modal.vm = SimpleNamespace(sections=())  # type: ignore[attr-defined]

    scope = WatchScope("athena", "dev", "eu-west-1", "chosen")
    assert modal._section(scope) is None  # type: ignore[attr-defined]


@pytest.mark.parametrize("current_scope", [True, False], ids=["add-current", "no-current"])
async def test_refresh_all_moves_focus_to_the_list_while_it_runs(current_scope):
    """Refresh all disabled itself and Textual moved focus to a sibling action.

    The next Enter then pressed Add current scope or Remove scope; the second
    one removed the scope that was refreshing.
    """
    import asyncio

    watch = WatchScope("athena", "dev", "eu-west-1", "chosen")
    gate = asyncio.Event()

    async def read(scope):
        await gate.wait()
        return OverviewPage((OverviewEntry(watch, "run-1", "FAILED"),))

    async def current():
        return True

    vm = ScopedOverviewVM(
        connection=Connection("dev", "aws", "eu-west-1", "config", profile="dev"),
        read=read,
        source_is_current=current,
    )
    vm.add(watch)
    app = OverviewApp(vm, watch if current_scope else None)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await focus(app, pilot, "overview-refresh")
            await pilot.press("enter")
            await wait_until(lambda: vm.busy, what="the refresh to run")
            listing = app.screen.query_one(OptionList)
            await wait_until(lambda: app.focused is listing, what="focus on the scope list")
            await pilot.press("enter")
            gate.set()
            await wait_until(lambda: not vm.busy, what="the refresh to finish")
            assert [section.scope for section in vm.sections] == [watch]
            assert app.focused is listing
    finally:
        gate.set()
        await vm.shutdown()


async def test_retry_of_one_scope_does_not_cancel_refresh_all_for_the_others():
    """Retry replaced Refresh all's exclusive worker.

    The replacement canceled the other scopes' reads, and they showed
    "Refresh canceled" although the user retried only one scope.
    """
    import asyncio

    slow = WatchScope("athena", "dev", "eu-west-1", "slow")
    fast = WatchScope("athena", "dev", "eu-west-1", "fast")
    gate = asyncio.Event()
    calls = []

    async def read(scope):
        calls.append(scope)
        if scope == slow:
            await gate.wait()
        return OverviewPage((OverviewEntry(scope, "run-1", "SUCCEEDED"),))

    async def current():
        return True

    vm = ScopedOverviewVM(
        connection=Connection("dev", "aws", "eu-west-1", "config", profile="dev"),
        read=read,
        source_is_current=current,
    )
    vm.add(slow)
    vm.add(fast)
    app = OverviewApp(vm, None)

    def state(scope):
        return next(section for section in vm.sections if section.scope == scope).state

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            modal = app.screen
            await focus(app, pilot, "overview-refresh")
            await pilot.press("enter")
            await wait_until(lambda: state(fast) == "ready", what="the fast scope to load")
            assert state(slow) == "loading"
            listing = modal.query_one(OptionList)
            listing.highlighted = next(
                index for index, row in enumerate(modal._rows) if row == (fast, None)
            )
            retry = modal.query_one("#overview-retry")
            await wait_until(lambda: not retry.disabled, what="Retry for the fast scope")
            await focus(app, pilot, "overview-retry")
            await pilot.press("enter")
            await wait_until(lambda: calls.count(fast) == 2, what="the retried read")
            await wait_until(lambda: state(fast) == "ready", what="the retried scope to load")
            gate.set()
            await wait_until(lambda: not vm.busy, what="Refresh all to finish")
            slow_section = next(section for section in vm.sections if section.scope == slow)
            assert (slow_section.state, slow_section.error_text) == ("ready", None)
    finally:
        gate.set()
        await vm.shutdown()
