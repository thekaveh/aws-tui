"""Left and Right move the focus between the footer buttons of a dialog.

The App binds Left and Right without priority, and Textual stops the binding
chain at the first modal screen, so the App's Left and Right handlers never ran
inside a dialog. Each dialog binds the keys itself, as ``ConfirmModal`` does. A
focused Input comes first in the chain and keeps its own Left and Right.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from itertools import pairwise

import pytest
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widgets import Input

from aws_tui.app import AwsTuiApp
from aws_tui.domain.s3_object_details import S3ObjectDetails
from aws_tui.ui.widgets.file_operation_modals import FileNameModal, MoveReviewModal
from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.ui.widgets.pane_listing_controls import FilterPaneModal, SortPaneModal
from aws_tui.ui.widgets.s3_versions import VersionDestinationModal
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import drain_workers, focus_and_settle, wait_until
from tests.integration import test_glue_comparison as glue
from tests.integration import test_recursive_upload as upload
from tests.integration import test_s3_object_details as details
from tests.integration import test_s3_versions as versions
from tests.integration import test_sync as sync
from tests.integration.test_keyboard_selection import seeded

Show = Callable[[Pilot[None]], Awaitable[Screen[object]]]
Opener = Callable[[pytest.FixtureRequest], Awaitable[tuple[AwsTuiApp, Show]]]


def _pushed(make: Callable[[AwsTuiApp], Screen[object]]) -> Opener:
    """Open a dialog by pushing it over the running app."""

    async def opener(request: pytest.FixtureRequest) -> tuple[AwsTuiApp, Show]:
        app = AwsTuiApp(request.getfixturevalue("app_context_factory")(fs=await seeded()))

        async def show(pilot: Pilot[None]) -> Screen[object]:
            await drain_workers(app)
            pane = app._focused_file_pane()
            await wait_until(
                lambda: pane.state in {PaneState.IDLE, PaneState.EMPTY},
                what="the focused pane to settle",
            )
            modal = make(app)
            await app.push_screen(modal)
            await wait_until(lambda: app.screen is modal, what="dialog on top")
            return modal

        return app, show

    return opener


async def _recursive_upload(request: pytest.FixtureRequest) -> tuple[AwsTuiApp, Show]:
    app, _fs, _ctx = await upload.setup(request.getfixturevalue("app_context_factory"))

    async def show(pilot: Pilot[None]) -> Screen[object]:
        await upload.select_folder(app, pilot)
        return await upload.open_review(app, pilot)

    return app, show


async def _sync(request: pytest.FixtureRequest) -> tuple[AwsTuiApp, Show]:
    app, _fs, _root = await sync.setup(request.getfixturevalue("app_context_factory"))

    async def show(pilot: Pilot[None]) -> Screen[object]:
        await upload.select_folder(app, pilot)
        return await sync.open_review(app, pilot)

    return app, show


async def _object_details(request: pytest.FixtureRequest) -> tuple[AwsTuiApp, Show]:
    app, fs, _ctx = await details.make_app(request.getfixturevalue("app_context_factory"))
    fs.queue_details(S3ObjectDetails(bucket="bucket", key="a.txt", content_type="text/plain"))

    async def show(pilot: Pilot[None]) -> Screen[object]:
        await details.select_file(app, pilot)
        return await details.opened(app, pilot)

    return app, show


async def _versions(request: pytest.FixtureRequest) -> tuple[AwsTuiApp, Show]:
    app, _fs, _ctx = await versions.make_app(request.getfixturevalue("app_context_factory"))

    async def show(pilot: Pilot[None]) -> Screen[object]:
        await versions.select_file(app, pilot)
        modal = await versions.open_browser(app, pilot)
        # The footer actions stay disabled until a historical version is highlighted.
        await pilot.press("down")
        await wait_until(
            lambda: modal.vm.selected is not None and not modal.vm.selected.is_delete_marker,
            what="a historical version highlighted",
        )
        return modal

    return app, show


async def _glue_comparison(request: pytest.FixtureRequest) -> tuple[AwsTuiApp, Show]:
    app, ctx, session, *_ = glue.make_app(
        request.getfixturevalue("tmp_path"), request.getfixturevalue("monkeypatch")
    )

    async def show(pilot: Pilot[None]) -> Screen[object]:
        screen, _page, _before = await glue.open_comparison(app, ctx, session, pilot)
        return screen

    return app, show


_file_name = _pushed(lambda _app: FileNameModal(title="New file", location="/", initial="a.txt"))
_move_review = _pushed(
    lambda _app: MoveReviewModal(
        source_identity="local",
        destination_identity="s3",
        source_paths=("/src/a.txt",),
        destination_path="/dest",
    )
)
_version_destination = _pushed(
    lambda _app: VersionDestinationModal(mode="download", scope="s3://bucket/a.txt", value="a.txt")
)
_filter = _pushed(lambda app: FilterPaneModal(app._focused_file_pane()))
_sort = _pushed(lambda app: SortPaneModal(app._focused_file_pane()))


def _adjacent_buttons(modal: Screen[object]) -> tuple[ModalButton, ModalButton] | None:
    chain = modal.focus_chain
    for first, second in pairwise(chain):
        if isinstance(first, ModalButton) and isinstance(second, ModalButton):
            return first, second
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "open_dialog",
    [
        pytest.param(_file_name, id="file-name"),
        pytest.param(_move_review, id="move-review"),
        pytest.param(_version_destination, id="version-destination"),
        pytest.param(_filter, id="filter-loaded-entries"),
        pytest.param(_sort, id="sort-loaded-entries"),
        pytest.param(_recursive_upload, id="recursive-upload"),
        pytest.param(_sync, id="sync"),
        pytest.param(_object_details, id="s3-object-details"),
        pytest.param(_versions, id="s3-versions"),
        pytest.param(_glue_comparison, id="glue-comparison"),
    ],
)
async def test_right_then_left_moves_focus_between_footer_buttons(
    request: pytest.FixtureRequest, open_dialog: Opener
) -> None:
    app, show = await open_dialog(request)
    async with app.run_test(size=(120, 40)) as pilot:
        modal = await show(pilot)
        await wait_until(
            lambda: _adjacent_buttons(modal) is not None,
            what=f"two adjacent focusable buttons in {type(modal).__name__}",
        )
        pair = _adjacent_buttons(modal)
        assert pair is not None
        first, second = pair
        await focus_and_settle(first, require_focusable=True)

        await pilot.press("right")
        await wait_until(
            lambda: app.focused is second,
            what=f"Right to focus {second.button_id!r} after {first.button_id!r}",
        )

        await pilot.press("left")
        await wait_until(
            lambda: app.focused is first,
            what=f"Left to focus {first.button_id!r} again",
        )
        assert app.screen is modal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "open_dialog",
    [
        pytest.param(_file_name, id="file-name"),
        pytest.param(_version_destination, id="version-destination"),
        pytest.param(_filter, id="filter-loaded-entries"),
    ],
)
async def test_left_and_right_in_a_focused_dialog_field_move_its_text_cursor(
    request: pytest.FixtureRequest, open_dialog: Opener
) -> None:
    app, show = await open_dialog(request)
    async with app.run_test(size=(120, 40)) as pilot:
        modal = await show(pilot)
        field = modal.query_one(Input)
        field.value = "abc"
        await focus_and_settle(field, require_focusable=True)

        await pilot.press("home", "right", "right")
        await wait_until(lambda: field.cursor_position == 2, what="Right to move the cursor")
        await pilot.press("left")
        await wait_until(lambda: field.cursor_position == 1, what="Left to move the cursor")

        assert app.focused is field
        assert field.value == "abc"
