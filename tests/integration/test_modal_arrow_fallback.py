"""Up, Down and Enter reach a modal's focused control under the app's priority bindings.

The App's priority bindings take these keys before the modal. A modal without its own
handler swallowed Up and Down, so a focused list or scroll area never moved, and Enter
in a clone field went to Submit instead of Review.
"""

from __future__ import annotations

import pytest
from textual.widgets import OptionList, Static

from aws_tui.app import AwsTuiApp
from aws_tui.ui.widgets.athena.authoring_dialogs import SqlChoiceModal
from aws_tui.ui.widgets.emr_serverless.clone_modal import JobRunCloneModal
from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal
from tests.helpers import drain_workers, wait_until
from tests.integration.conftest import AppContextBuilder
from tests.integration.test_workspace_manager import make_workspace_app, open_manager


@pytest.mark.asyncio
async def test_down_scrolls_a_focused_path_list_in_the_move_review(
    app_context_factory: AppContextBuilder,
) -> None:
    app = AwsTuiApp(app_context_factory())
    async with app.run_test(size=(100, 24)) as pilot:
        modal = MoveReviewModal(
            source_identity="local",
            destination_identity="s3",
            source_paths=tuple(f"/src/item-{index:03}.txt" for index in range(60)),
            destination_path="/dest",
        )
        await app.push_screen(modal)
        paths = modal.query_one("#file-move-paths")
        paths.focus()
        await wait_until(lambda: app.focused is paths and paths.max_scroll_y > 0, what="list")

        await pilot.press("down", "down", "down")

        await wait_until(lambda: paths.scroll_offset.y == 3, what="three lines scrolled")
        await pilot.press("up")
        await wait_until(lambda: paths.scroll_offset.y == 2, what="one line back")


@pytest.mark.asyncio
async def test_down_moves_the_highlight_of_a_sql_choice_list(
    app_context_factory: AppContextBuilder,
) -> None:
    app = AwsTuiApp(app_context_factory())
    async with app.run_test(size=(100, 30)) as pilot:
        chosen: list[str | None] = []
        modal = SqlChoiceModal("SQL authoring", tuple((str(i), f"choice {i}") for i in range(5)))
        await app.push_screen(modal, callback=chosen.append)
        options = modal.query_one(OptionList)
        await wait_until(lambda: app.focused is options, what="choice list focused")
        start = options.highlighted or 0

        await pilot.press("down", "down")
        await wait_until(lambda: options.highlighted == start + 2, what="two choices down")
        await pilot.press("enter")

        await wait_until(lambda: chosen == [str(start + 2)], what="middle choice picked")


@pytest.mark.asyncio
async def test_enter_in_a_clone_field_opens_the_review_and_down_scrolls_it(
    app_context_factory: AppContextBuilder,
) -> None:
    from tests.unit.vm.emr_serverless.test_new_job_vm import fill, make

    app = AwsTuiApp(app_context_factory())
    vm, _client = make()
    fill(vm)
    try:
        async with app.run_test(size=(100, 30)) as pilot:
            modal = JobRunCloneModal(vm)
            await app.push_screen(modal)
            name = modal.query_one("#clone-name")
            name.focus()
            await wait_until(lambda: app.focused is name, what="name field focused")

            await pilot.press("enter")

            await wait_until(lambda: modal.reviewing, what="review opened by Enter")
            review = modal.query_one("#clone-review-scroll")
            modal.query_one("#clone-review", Static).update(
                "\n".join(f"review line {index}" for index in range(80))
            )
            await wait_until(
                lambda: app.focused is review and review.max_scroll_y > 0, what="review overflow"
            )
            await pilot.press("down", "down")
            await wait_until(lambda: review.scroll_offset.y == 2, what="review scrolled")
            modal.action_cancel()
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_down_from_the_workspace_name_field_moves_the_list_highlight(
    tmp_path, monkeypatch
) -> None:
    from aws_tui.domain.workspace_store import WorkspaceStore

    app, ctx = make_workspace_app(tmp_path, monkeypatch)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await drain_workers(app)
            store = WorkspaceStore(path=ctx.config_store.path.parent / "workspaces.json")
            for name in ("Alpha", "Beta", "Gamma"):
                store.save(app._capture_navigation_workspace(name))
            await open_manager(app, pilot)
            listing = app.screen.query_one("#workspace-list", OptionList)
            await wait_until(lambda: listing.option_count >= 3, what="three workspaces")
            assert app.focused is app.screen.query_one("#workspace-name")
            start = listing.highlighted or 0

            await pilot.press("down", "down")
            await wait_until(lambda: listing.highlighted == start + 2, what="two rows down")
            await pilot.press("up")
            await wait_until(lambda: listing.highlighted == start + 1, what="one row up")
            await pilot.press("escape")
    finally:
        ctx.root_vm.dispose()
        ctx.log_sink.close()
