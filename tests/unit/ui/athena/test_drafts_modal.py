from __future__ import annotations

import asyncio
from html import unescape

import pytest
from textual.app import App
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, OptionList, Static

from aws_tui.infra.athena_draft_store import DraftPermit
from tests.athena_drafts_helpers import record, runtime_at
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    drain_workers,
    focus_and_settle,
    terminal_frame,
    wait_for_queued_callbacks,
    wait_until,
)
from tests.unit.vm.athena.test_page_vm import PageClient, make_page_vm


async def manager_loaded(app: App[object], modal: Screen[object]) -> None:
    """Wait until the pushed manager has mounted and its load worker has finished.

    ``drain_workers`` straight after ``push_screen`` can run before the screen mounts
    and starts that worker, and then it waits for nothing. The worker projects the
    drafts into the controls when it finishes.
    """
    await wait_until(lambda: modal.is_mounted, what="drafts manager mounted")
    await drain_workers(app)


async def test_manager_selection_never_restores_and_escape_closes(tmp_path):
    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal

    runtime, store = runtime_at(tmp_path)
    page = make_page_vm(PageClient(), drafts=runtime)
    await page.setup()
    assert store.save(record(), permit=DraftPermit()).code is None
    app = App()
    results = []
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal, results.append)
            await manager_loaded(app, modal)
            assert len(modal.query_one(OptionList)._options) == 1
            await pilot.press("enter", "down", "enter")
            assert page.query.sql == ""
            assert "SELECT" not in app.export_screenshot()
            await pilot.press("escape")
            await pilot.pause()
            assert results == ["closed"]
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


async def test_draft_context_values_show_control_characters_as_escapes(tmp_path):
    """The manager showed each saved context value as written, so ESC and an 8-bit
    CSI reached the terminal and a line feed drew a forged detail line.

    Athena NameString and DatabaseString have no pattern, so a federated catalog
    can return such a name.
    """
    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal

    runtime, store = runtime_at(tmp_path)
    page = make_page_vm(PageClient(), drafts=runtime)
    await page.setup()
    context = ("analytics", "us-west-2", "primary", DATA_CONTROL_SEQUENCES, "db\nSaved: forged")
    assert store.save(record(context=context), permit=DraftPermit()).code is None
    app = App()
    try:
        async with app.run_test(size=(160, 40)):
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal)
            await manager_loaded(app, modal)
            option = modal.query_one(OptionList).get_option_at_index(0)
            detail = str(modal.query_one("#athena-drafts-detail", Static).content)

            assert_no_data_control_sequences(terminal_frame(app))
            assert str(option.prompt).endswith(
                f"{DATA_CONTROL_SEQUENCES_SHOWN} · db\\nSaved: forged"
            )
            assert f"Catalog: {DATA_CONTROL_SEQUENCES_SHOWN}" in detail
            assert "Database: db\\nSaved: forged" in detail
            assert detail.count("\nSaved: ") == 1, "the database name drew a forged Saved line"
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


async def test_long_metadata_keyboard_scroll_renders_saved_and_error(tmp_path):
    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal

    runtime, store = runtime_at(tmp_path)
    page = make_page_vm(PageClient(), drafts=runtime)
    await page.setup()
    long_context = (
        "analytics" + "[literal] " * 80,
        "us-west-2",
        "primary",
        "AwsDataCatalog",
        "default",
    )
    assert store.save(record(context=long_context), permit=DraftPermit()).code is None
    page._draft_recovery_error = (
        "Draft context is unavailable or changed. Select the exact original context and retry."
    )
    app = App()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal)
            await manager_loaded(app, modal)
            detail = modal.query_one("#athena-drafts-detail-scroll", VerticalScroll)
            await focus_and_settle(detail)
            assert "Connection:" in unescape(app.export_screenshot())
            for _ in range(30):
                await pilot.press("down")
            await pilot.pause()
            assert detail.scroll_y > 0
            svg = unescape(app.export_screenshot()).replace("\xa0", " ")
            assert "Database: default" in svg
            assert "Saved:" in svg
            rows = app.screen._compositor.render_strips()
            visible = "".join(
                row.crop(detail.content_region.x, detail.content_region.right).text.rstrip()
                for row in rows[detail.content_region.y : detail.content_region.bottom]
            )
            from rich.text import Text

            warning = page.draft_recovery_error
            expected = Text(warning).wrap(app.console, detail.content_size.width)
            assert "".join(row.plain.rstrip(" ") for row in expected) in visible
            assert page.query.sql == ""
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


async def test_manager_loading_disables_recovery_without_blocking_keyboard(tmp_path, monkeypatch):
    from threading import Event

    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal
    from tests.helpers import wait_until

    runtime, store = runtime_at(tmp_path)
    page = make_page_vm(PageClient(), drafts=runtime)
    await page.setup()
    gate, started = Event(), Event()
    original = store.list

    def blocked():
        started.set()
        assert gate.wait(10)
        return original()

    monkeypatch.setattr(store, "list", blocked)
    app = App()
    try:
        async with app.run_test() as pilot:
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal)
            await wait_until(started.is_set, what="manager list worker running")
            await pilot.pause()
            for name in ("restore", "delete", "clear"):
                assert modal.query_one(f"#athena-drafts-{name}", Button).disabled
            await pilot.press("tab", "escape")
            await pilot.pause()
            assert app.screen is not modal
            assert page.query.sql == ""
    finally:
        gate.set()
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


async def test_manager_nonregular_warning_and_clear_preserve_targets(tmp_path):
    from textual.widgets import Static

    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal
    from aws_tui.ui.widgets.confirm_modal import ConfirmModal
    from tests.helpers import wait_until

    runtime, _store = runtime_at(tmp_path)
    page = make_page_vm(PageClient(), drafts=runtime)
    await page.setup()
    target = tmp_path / "private-target"
    target.write_text("PRIVATE_EXTERNAL")
    owned = runtime.directory / (record().id + ".json")
    runtime.directory.mkdir(exist_ok=True)
    owned.symlink_to(target)
    app = App()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal)
            await manager_loaded(app, modal)
            assert "1 local draft record(s)" in str(
                modal.query_one("#athena-drafts-warning", Static).content
            )
            assert "PRIVATE_EXTERNAL" not in app.export_screenshot()
            clear = modal.query_one("#athena-drafts-clear", Button)
            assert not clear.disabled
            await focus_and_settle(clear)
            await pilot.press("enter")
            await wait_until(
                lambda: isinstance(app.screen, ConfirmModal), what="safe clear confirm"
            )
            await pilot.press("tab", "enter")
            await drain_workers(app)
            assert not owned.is_symlink()
            assert target.read_text() == "PRIVATE_EXTERNAL"
            assert runtime.skipped == 0
            owned.mkdir(parents=True)
            (owned / "nested").write_text("PRIVATE_NESTED")
            await runtime.refresh()
            await pilot.pause()
            await focus_and_settle(clear)
            await pilot.press("enter")
            await wait_until(lambda: isinstance(app.screen, ConfirmModal), what="directory confirm")
            await pilot.press("tab", "enter")
            await drain_workers(app)
            assert owned.is_dir()
            assert (owned / "nested").read_text() == "PRIVATE_NESTED"
            assert runtime.skipped == 1
            assert runtime.error_text
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


@pytest.mark.parametrize(
    ("removed_id", "callback"),
    [
        *(
            (name, "runtime")
            for name in ("list", "warning", "detail", "restore", "delete", "clear", "keep")
        ),
        ("list", "highlight"),
        ("detail", "highlight"),
        ("list", "focus"),
        ("restore", "focus"),
    ],
)
async def test_manager_deferred_refresh_during_partial_child_teardown(
    tmp_path, removed_id, callback
):
    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal

    runtime, store = runtime_at(tmp_path)
    page = make_page_vm(PageClient(), drafts=runtime)
    await page.setup()
    assert store.save(record(), permit=DraftPermit()).code is None
    app = App()
    try:
        async with app.run_test() as pilot:
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal)
            await manager_loaded(app, modal)
            listing = modal.query_one(OptionList)
            highlighted = OptionList.OptionHighlighted(listing, listing.get_option_at_index(0), 0)
            await modal.query_one(f"#athena-drafts-{removed_id}").remove()
            assert not modal.query(f"#athena-drafts-{removed_id}")
            assert modal.is_mounted
            assert modal.is_attached
            assert modal.is_running
            if callback == "runtime":
                await runtime.refresh()
            elif callback == "highlight":
                modal.post_message(highlighted)
            else:
                if removed_id == "list":
                    modal.query_one("#athena-drafts-restore", Button).disabled = True
                modal.call_after_refresh(modal._restore_action_focus, "athena-drafts-restore")
            # The premise is that the queued callback runs after the child is gone.
            await wait_for_queued_callbacks(modal)
            assert len(runtime.items) == 1
            assert page.query.sql == ""
            await pilot.press("escape")
            await pilot.pause()
            assert app.screen is not modal
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


@pytest.mark.parametrize("remove_detail", [True, False], ids=["missing-detail", "healthy"])
async def test_manager_main_refresh_requires_complete_projection(tmp_path, remove_detail):
    from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal

    runtime, store = runtime_at(tmp_path)
    client = PageClient()
    page = make_page_vm(client, drafts=runtime)
    await page.setup()
    initial = record()
    assert store.save(initial, permit=DraftPermit()).code is None
    app = App()
    try:
        async with app.run_test() as pilot:
            modal = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(modal)
            await manager_loaded(app, modal)
            listing = modal.query_one(OptionList)
            warning = modal.query_one("#athena-drafts-warning", Static)
            buttons = [
                modal.query_one(f"#athena-drafts-{name}", Button)
                for name in ("restore", "delete", "clear", "keep")
            ]

            def projection():
                return (
                    tuple(
                        (
                            listing.get_option_at_index(index).id,
                            str(listing.get_option_at_index(index).prompt),
                        )
                        for index in range(listing.option_count)
                    ),
                    tuple(modal._ids),
                    listing.highlighted,
                    modal._selected_id(),
                    warning.display,
                    str(warning.content),
                    tuple(button.disabled for button in buttons),
                )

            before = projection()
            assert listing.option_count == 1
            assert modal._selected_id() == initial.id
            assert not warning.display
            assert not any(button.disabled for button in buttons)
            if remove_detail:
                await modal.query_one("#athena-drafts-detail", Static).remove()
                assert not modal.query("#athena-drafts-detail")
            assert modal.is_mounted
            assert modal.is_attached
            assert modal.is_running

            assert store.delete(initial.id).code is None
            for connection in ("second", "third"):
                saved = record(
                    context=(connection, "us-west-2", "primary", "AwsDataCatalog", "default")
                )
                assert store.save(saved, permit=DraftPermit()).code is None
            unreadable = record(
                context=("unreadable", "us-west-2", "primary", "AwsDataCatalog", "default")
            )
            (runtime.directory / f"{unreadable.id}.json").write_text("invalid record")
            await runtime.refresh()
            assert len(runtime.items) == 2
            assert runtime.skipped == 1

            completed = asyncio.Event()

            def refresh_once():
                assert modal.is_mounted
                assert modal.is_attached
                assert modal.is_running
                modal._refresh_drafts()
                completed.set()

            modal.call_after_refresh(refresh_once)
            await asyncio.wait_for(completed.wait(), timeout=5)
            if remove_detail:
                assert projection() == before
            else:
                assert listing.option_count == 2
                assert set(modal._ids) == {row.id for row in runtime.items}
                assert modal._selected_id() in modal._ids
                assert modal._selected_id() != initial.id
                assert warning.display
                assert "1 local draft record(s)" in str(warning.content)
                assert not any(button.disabled for button in buttons)

            await pilot.press("escape")
            await pilot.pause()
            assert modal._subscription.is_disposed
            # Closing the borrowed modal leaves the runtime owner available.
            await runtime.refresh()
            replacement = AthenaDraftsModal(page, hub=page._hub)
            app.push_screen(replacement)
            await manager_loaded(app, replacement)
            assert replacement.query_one(OptionList).option_count == 2
            assert replacement.query_one("#athena-drafts-warning", Static).display
            assert "Saved:" in str(replacement.query_one("#athena-drafts-detail", Static).content)
            assert await runtime.clear()
            # Runtime completion does not wait for the deferred modal projection.
            await wait_until(
                lambda: replacement.query_one(OptionList).option_count == 0,
                what="cleared drafts projected in replacement manager",
            )
            assert replacement.query_one(OptionList).option_count == 0
            assert replacement._selected_id() is None
            assert not replacement.query_one("#athena-drafts-warning", Static).display
            expected = "No local drafts"
            if page.draft_recovery_error:
                expected += "\n" + page.draft_recovery_error
            assert str(replacement.query_one("#athena-drafts-detail", Static).content) == expected
            for name in ("restore", "delete", "clear"):
                assert replacement.query_one(f"#athena-drafts-{name}", Button).disabled
            assert not replacement.query_one("#athena-drafts-keep", Button).disabled
            assert page.query.sql == ""
            assert client.start_calls == []
            assert client.result_calls == []
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


async def test_a_draft_block_says_why_run_is_disabled(tmp_path):
    """A failed draft source check disabled Run while the status read "Ready · read-only SQL".

    The status now points to the Drafts manager, which gives the reason.
    """
    from textual.widgets import TextArea

    from aws_tui.ui.widgets.athena.page import AthenaPage
    from aws_tui.ui.widgets.athena.query_view import AthenaQueryView
    from tests.helpers import seed_athena_sql

    runtime, _store = runtime_at(tmp_path)

    async def source_changed() -> bool:
        return False

    page = make_page_vm(PageClient(), drafts=runtime, source_is_current=source_changed)
    await page.setup()

    class _App(App[None]):
        def compose(self):
            yield AthenaPage(page, hub=page._hub)

    app = _App()
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            editor = app.query_one("#athena-editor", TextArea)
            await seed_athena_sql(pilot, page.query, editor, "SELECT 1")
            assert page.query.draft_execution_blocked
            assert page.draft_recovery_error is not None
            await wait_until(
                lambda: app.query_one("#athena-execute", Button).disabled, what="Run disabled"
            )
            await wait_for_queued_callbacks(app.query_one(AthenaQueryView))
            status = str(app.query_one("#athena-query-status", Static).render())

            assert "read-only SQL" not in status
            assert "Run blocked · see Drafts" in status
            assert page.query.sql == "SELECT 1"
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()


async def test_a_draft_block_replaces_an_authoring_message(tmp_path):
    """A context change that blocked the saved draft left the status on "SQL file opened".

    Execution states replace an authoring message; the draft block did not, so the
    status gave no reason why Run was disabled.
    """
    from aws_tui.ui.widgets.athena.page import AthenaPage
    from tests.unit.vm.athena.test_page_vm import _accept_sql_replacement

    runtime, _store = runtime_at(tmp_path)

    async def source_current() -> bool:
        return True

    client = PageClient()
    client.databases[("primary", "AwsDataCatalog")].append("analytics")
    page = make_page_vm(client, drafts=runtime, source_is_current=source_current)
    await page.setup()
    path = tmp_path / "query.sql"
    path.write_text("SELECT 1")

    class _App(App[None]):
        def compose(self):
            yield AthenaPage(page, hub=page._hub)

    app = _App()
    try:
        async with app.run_test(size=(120, 40)):
            status = app.query_one("#athena-query-status", Static)
            assert await page.authoring.open_sql(path, confirm=_accept_sql_replacement)
            await wait_until(lambda: page.query.draft_state == "saved", what="draft saved")
            await wait_until(
                lambda: "SQL file opened" in str(status.render()), what="authoring message shown"
            )
            assert not page.query.draft_execution_blocked

            await page.select_database("analytics", confirm=_accept_sql_replacement)

            assert page.query.context.database == "analytics"
            assert page.query.draft_execution_blocked
            assert page.authoring.status_message == "SQL file opened"
            await wait_until(
                lambda: "Run blocked · see Drafts" in str(status.render()),
                what="the status to show the draft block",
            )
            assert page.query.sql == "SELECT 1"
            assert client.start_calls == []
    finally:
        await page.shutdown()
        page.dispose()
        await runtime.shutdown()
        runtime.dispose()
