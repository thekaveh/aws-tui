import asyncio
import contextlib
import csv
import io
import json
import os

import pytest
from textual.widgets import Input, Select, Static, Switch

from aws_tui.app import AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.query import ResultColumn, ResultPage
from aws_tui.infra.aws_session import TokenProbeResult, TokenState
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.ui.widgets.athena.export_modal import AthenaExportModal
from aws_tui.ui.widgets.athena.page import AthenaPage
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot
from aws_tui.vm.chrome.toast_vm import ToastLevel
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    EVENT_TIMEOUT_SECONDS,
    assert_no_data_control_sequences,
    focus_and_settle,
    terminal_frame,
    wait_until,
)
from tests.integration.test_athena_page import _mounted_athena_app
from tests.integration.test_glue_page import open_service
from tests.unit.vm.athena.test_page_vm import PageClient


async def open_export(app, page, pilot):
    await page.results.load("history-primary", from_history=True)
    await page.select_view("results")
    await pilot.pause()
    await focus_and_settle(app.query_one("#athena-export-results"))
    await pilot.press("enter")
    await wait_until(lambda: bool(app.screen.query("#athena-export-path")), what="export form")
    await pilot.pause()
    return app.screen


@pytest.mark.parametrize("format", ["csv", "json"])
async def test_loaded_results_export_requires_review_and_preserves_projection(tmp_path, format):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):

        async def data(_execution_id, *, start_token=None):
            return ResultPage(
                (ResultColumn("value", "varchar", "NULLABLE"),),
                (("one",), ("two",), ("one again",)),
                None,
            )

        client.get_results_page = data
        modal = await open_export(app, page, pilot)
        page.results.set_filter("one")
        path = tmp_path / f"result.{format}"
        modal.query_one("#athena-export-path", Input).value = str(path)
        modal.query_one("#athena-export-format", Select).value = format
        await focus_and_settle(modal.query_one("#athena-export-review"))
        await pilot.press("enter")
        await wait_until(lambda: page.exports.review is not None, what="export review")
        assert not path.exists()
        assert "Loaded view" in str(modal.query_one("#athena-export-summary", Static).render())
        expected = page.results.visible_rows
        assert expected
        page.results.set_filter("two")  # The reviewed projection is immutable.
        await focus_and_settle(modal.query_one("#athena-export-write"))
        await pilot.press("enter")
        await wait_until(lambda: page.exports.receipt is not None, what="published export")
        await pilot.pause()
        assert "Export saved" in str(modal.query_one("#athena-export-status", Static).render())
        if format == "json":
            assert json.loads(path.read_text())["rows"] == [list(row) for row in expected]
        else:
            rows = list(csv.reader(io.StringIO(path.read_text())))
            assert rows[0] == [column.name for column in page.results.columns]
            assert len(rows) == len(expected) + 1
        assert client.start_calls == []
        await pilot.press("escape")


async def test_cancelled_export_review_creates_no_file(tmp_path):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):
        modal = await open_export(app, page, pilot)
        path = tmp_path / "cancelled.csv"
        modal.query_one("#athena-export-path", Input).value = str(path)
        await focus_and_settle(modal.query_one("#athena-export-review"))
        await pilot.press("enter")
        await wait_until(lambda: page.exports.review is not None, what="export review")
        await pilot.press("escape")
        assert not path.exists()
        assert client.start_calls == []


async def review_export(modal, page, pilot, path):
    modal.query_one("#athena-export-path", Input).value = str(path)
    await focus_and_settle(modal.query_one("#athena-export-review"))
    await pilot.press("enter")
    await wait_until(
        lambda: not page.exports.busy and page.exports.review is not None,
        what="ready export review",
    )
    await pilot.pause()


async def test_completed_export_toast_goes_through_the_app_toast_stack(tmp_path):
    """The completion toast used Textual's notify, outside the app's toast taxonomy."""
    async with _mounted_athena_app(tmp_path) as (app, ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        await review_export(modal, page, pilot, tmp_path / "toast.csv")
        await focus_and_settle(modal.query_one("#athena-export-write"))
        await pilot.press("enter")
        await wait_until(
            lambda: not page.exports.busy and modal._review is None, what="export settled"
        )
        assert page.exports.receipt is not None

        toasts = [
            toast.model
            for toast in ctx.root_vm.chrome.toast_stack.toasts
            if "Athena export completed" in toast.model.text
        ]
        assert len(toasts) == 1
        assert toasts[0].level is ToastLevel.SUCCESS
        assert "Transfer:" in toasts[0].text
        await pilot.press("escape")


@pytest.mark.parametrize("format", ["csv", "json", "original"])
async def test_complete_export_ignores_projection_and_uses_original_execution(tmp_path, format):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):
        columns = (ResultColumn("duplicate", "varchar", "NULLABLE"),) * 2
        calls = []

        async def data(execution_id, *, start_token=None):
            calls.append((execution_id, start_token))
            return ResultPage(
                columns,
                ((None, ""), ("\\N", "one")) if start_token is None else (("two", "three"),),
                "second" if start_token is None else None,
            )

        artifacts = []

        async def original(detail, *, max_bytes, chunk_bytes):
            artifacts.append(detail)
            yield b"original AWS bytes\n"

        client.get_results_page = data
        client.iter_result_artifact = original
        modal = await open_export(app, page, pilot)
        page.results.set_filter("one")
        assert len(page.results.visible_rows) == 1
        calls.clear()
        modal.query_one("#athena-export-scope", Select).value = "complete"
        modal.query_one("#athena-export-format", Select).value = format
        path = tmp_path / "complete.data"
        await review_export(modal, page, pilot, path)
        summary = str(modal.query_one("#athena-export-summary", Static).render())
        assert "Unknown" in summary
        assert "history-primary" in summary
        await focus_and_settle(modal.query_one("#athena-export-write"))
        await pilot.press("enter")
        await wait_until(lambda: page.exports.receipt is not None, what="complete export")
        if format == "original":
            assert path.read_bytes() == b"original AWS bytes\n"
            assert artifacts[0].summary.ref.execution_id == "history-primary"
            assert calls == []
        else:
            assert calls == [("history-primary", None), ("history-primary", "second")]
            assert page.exports.receipt.rows == 3
            if format == "json":
                value = json.loads(path.read_text())
                assert [column["name"] for column in value["columns"]] == ["duplicate", "duplicate"]
                assert value["rows"] == [[None, ""], ["\\N", "one"], ["two", "three"]]
        assert client.start_calls == []
        await pilot.press("escape")


@pytest.mark.skipif(os.name == "nt", reason="POSIX control characters in a local folder name")
async def test_export_review_shows_control_characters_in_source_and_destination_as_escapes(
    tmp_path,
):
    """The review showed the source names and the destination path as written, so
    ESC and an 8-bit CSI reached the terminal and a line feed drew a forged line.

    Athena NameString has no pattern, and a local name can hold a line feed.
    """
    from dataclasses import replace

    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        prepare = page.exports.prepare

        async def provider_names(**kwargs):
            review = await prepare(**kwargs)
            assert review is not None
            context = replace(
                review.context, workgroup=f"wg{DATA_CONTROL_SEQUENCES}", database="db\nRows: 0"
            )
            return replace(review, context=context)

        page.exports.prepare = provider_names
        folder = tmp_path / f"out{DATA_CONTROL_SEQUENCES}\nRows: 0"
        folder.mkdir()
        await review_export(modal, page, pilot, folder / "result.csv")
        summary = modal.query_one("#athena-export-summary", Static)
        await wait_until(lambda: "Workgroup: wg" in str(summary.render()), what="review summary")
        shown = str(summary.render())

        assert_no_data_control_sequences(terminal_frame(app))
        assert f"Workgroup: wg{DATA_CONTROL_SEQUENCES_SHOWN} · " in shown
        assert f"/out{DATA_CONTROL_SEQUENCES_SHOWN}\\nRows: 0/result.csv" in shown
        assert shown.count("\nRows: ") == 1, "a name drew a forged Rows line"
        await pilot.press("escape")


@pytest.mark.parametrize("changed", [False, True])
async def test_existing_export_requires_explicit_versioned_replacement(tmp_path, changed):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):
        modal = await open_export(app, page, pilot)
        path = tmp_path / "existing.csv"
        path.write_bytes(b"prior")
        await review_export(modal, page, pilot, path)
        write = modal.query_one("#athena-export-write")
        assert write.disabled
        assert path.read_bytes() == b"prior"
        toggle = modal.query_one("#athena-export-replace", Switch)
        await focus_and_settle(toggle)
        await pilot.press("space")
        if changed:
            path.write_bytes(b"external changed bytes")
        await focus_and_settle(write)
        await pilot.press("enter")
        await wait_until(
            lambda: not page.exports.busy and modal._review is None, what="export settled"
        )
        if changed:
            assert page.exports.receipt is None
            assert path.read_bytes() == b"external changed bytes"
        else:
            assert page.exports.receipt is not None
            assert path.read_bytes() != b"prior"
        assert client.start_calls == []
        await pilot.press("escape")


async def test_enter_in_the_path_field_reviews_and_enter_on_replace_toggles_it(tmp_path):
    """Enter is the app's priority key; the dialog ignored it in the field and on the switch."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):
        modal = await open_export(app, page, pilot)
        path = tmp_path / "existing.csv"
        path.write_bytes(b"prior")
        field = modal.query_one("#athena-export-path", Input)
        field.value = str(path)
        await focus_and_settle(field)

        await pilot.press("enter")
        await wait_until(
            lambda: not page.exports.busy and page.exports.review is not None,
            what="Enter in the path field to review the export",
        )
        await pilot.pause()
        assert path.read_bytes() == b"prior"

        toggle = modal.query_one("#athena-export-replace", Switch)
        write = modal.query_one("#athena-export-write")
        assert not toggle.value
        assert write.disabled
        await focus_and_settle(toggle)
        await pilot.press("enter")
        await wait_until(
            lambda: toggle.value and not write.disabled,
            what="Enter on Replace to turn it on and enable Export",
        )
        assert app.screen is modal
        assert path.read_bytes() == b"prior"
        assert client.start_calls == []
        await pilot.press("escape")


async def test_the_dialog_opens_with_export_disabled_and_no_replacement_switch(tmp_path):
    """The first refresh ran in on_mount, where Textual still reports not mounted."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        assert page.exports.review is None
        assert modal.query_one("#athena-export-write").disabled
        assert not modal.query_one("#athena-export-replace", Switch).display
        assert not modal.query_one("#athena-export-replace-label").display
        assert str(modal.query_one("#athena-export-review").render()) == "Review"
        assert app.focused is modal.query_one("#athena-export-path", Input)
        await pilot.press("escape")


async def test_a_reopened_dialog_does_not_show_the_earlier_dialogs_status(tmp_path):
    """The export VM lives with the page, so its last status outlives a dialog."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        await pilot.press("escape")
        await wait_until(lambda: app.screen is not modal, what="the first dialog to close")
        assert page.exports.status_message == "Export cancelled before publication"
        modal = await open_export(app, page, pilot)
        status = modal.query_one("#athena-export-status", Static)
        assert page.exports.status_message == ""
        assert str(status.render()) == ""
        await pilot.press("escape")


@pytest.mark.parametrize("route", ["enter-in-the-field", "click-review"])
@pytest.mark.parametrize("destination", ["empty", "missing-parent"])
async def test_a_refused_review_gives_the_focus_back_to_the_path_field(
    tmp_path, route, destination
):
    """Review disables the form while it checks the path, and that takes the focus
    away. A refused review enabled the path field again but left no control focused."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        field = modal.query_one("#athena-export-path", Input)
        summary = modal.query_one("#athena-export-summary", Static)
        field.value = "" if destination == "empty" else str(tmp_path / "missing" / "out.csv")
        await focus_and_settle(field)
        status_before = page.exports.status_message

        if route == "enter-in-the-field":
            await pilot.press("enter")
        else:
            await pilot.click(modal.query_one("#athena-export-review"))
        if destination == "empty":
            await wait_until(
                lambda: "Enter a local destination path." in str(summary.render()),
                what="the review to ask for a path",
            )
        else:
            await wait_until(
                lambda: (
                    not page.exports.busy
                    and page.exports.status_message
                    not in {status_before, "Preparing export review"}
                ),
                what="the review to refuse the missing parent folder",
            )

        await wait_until(
            lambda: app.focused is field,
            what="the path field to have the focus again",
        )
        assert not field.disabled
        assert modal._review is None
        assert page.exports.review is None
        assert app.screen is modal
        await pilot.press("escape")


@pytest.mark.parametrize("route", ["enter-in-the-field", "click-review"])
@pytest.mark.parametrize("destination", ["new", "existing"])
async def test_a_ready_review_focuses_the_next_step_and_never_close(tmp_path, route, destination):
    """A ready review hid the form and left no control focused, so Enter did nothing.

    Clicking Review left the focus on Close, so Enter closed the dialog and dropped
    the review. The next step is Replace for an existing file and Edit otherwise;
    Export never takes the focus, so Enter twice cannot write an unread review.
    """
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        path = tmp_path / "out.csv"
        if destination == "existing":
            path.write_bytes(b"prior")
        field = modal.query_one("#athena-export-path", Input)
        field.value = str(path)
        await focus_and_settle(field)

        if route == "enter-in-the-field":
            await pilot.press("enter")
        else:
            await pilot.click(modal.query_one("#athena-export-review"))
        await wait_until(
            lambda: not page.exports.busy and modal._review is not None and not modal._working,
            what="the export review to be ready",
        )
        expected = modal.query_one(
            "#athena-export-replace" if destination == "existing" else "#athena-export-review"
        )
        await wait_until(lambda: app.focused is not None, what="a control to have the focus")

        assert app.focused is expected
        assert app.focused is not modal.query_one("#athena-export-cancel")
        assert app.focused is not modal.query_one("#athena-export-write")
        await pilot.press("enter")
        await wait_until(
            lambda: (
                modal.query_one("#athena-export-replace", Switch).value
                if destination == "existing"
                else modal._review is None
            ),
            what="Enter to act on the focused next step",
        )
        assert app.screen is modal
        assert path.read_bytes() == b"prior" if destination == "existing" else not path.exists()
        await pilot.press("escape")


@pytest.mark.parametrize("first_attempt", ["success", "changed", "failure"])
async def test_new_review_requires_fresh_replacement_acknowledgment(
    tmp_path, monkeypatch, first_attempt
):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):
        modal = await open_export(app, page, pilot)
        first = tmp_path / "first.csv"
        first.write_bytes(b"first prior")
        second = tmp_path / "second.csv" if first_attempt == "success" else first
        if second != first:
            second.write_bytes(b"second prior")
        await review_export(modal, page, pilot, first)
        toggle = modal.query_one("#athena-export-replace", Switch)
        write = modal.query_one("#athena-export-write")
        assert not toggle.value
        assert write.disabled
        await focus_and_settle(toggle)
        await pilot.press("space")
        assert toggle.value
        assert not write.disabled
        if first_attempt == "changed":
            first.write_bytes(b"external changed version")
        with monkeypatch.context() as patch:
            if first_attempt == "failure":

                def fail_begin(*_args, **_kwargs):
                    raise OSError("private destination failure")

                patch.setattr(page.exports._files, "begin", fail_begin)
            await focus_and_settle(write)
            await pilot.press("enter")
            await wait_until(
                lambda: not page.exports.busy and modal._review is None,
                what="first export attempt settled",
            )
        if first_attempt == "success":
            assert page.exports.receipt is not None
            assert first.read_bytes() != b"first prior"
        else:
            assert page.exports.receipt is None
            assert first.read_bytes() == (
                b"external changed version" if first_attempt == "changed" else b"first prior"
            )
        # Consuming the old review must retire its acknowledgment immediately.
        assert not toggle.value
        prior = second.read_bytes()
        await review_export(modal, page, pilot, second)
        assert page.exports.review.destination.path == second
        assert not toggle.value
        assert write.disabled
        await pilot.click("#athena-export-write")
        assert second.read_bytes() == prior
        assert page.exports.receipt is None
        await focus_and_settle(toggle)
        await pilot.press("space")
        assert not write.disabled
        await focus_and_settle(write)
        await pilot.press("enter")
        await wait_until(
            lambda: page.exports.receipt is not None, what="freshly acknowledged export"
        )
        assert second.read_bytes() != prior
        assert client.start_calls == []
        await pilot.press("escape")


async def test_context_change_invalidates_export_review(tmp_path):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, client, pilot):
        modal = await open_export(app, page, pilot)
        path = tmp_path / "stale.csv"
        await review_export(modal, page, pilot, path)
        await page.select_workgroup("analysts")
        await wait_until(lambda: app.screen is not modal, what="stale export dismissed")
        assert page.exports.review is None
        assert not path.exists()
        assert client.start_calls == []


@pytest.mark.parametrize("route", ["key", "remap", "palette"])
async def test_export_action_available_through_real_app_routes(tmp_path, route):
    keymap = KeymapStore(overlay={"athena.export_results": "alt+z"}) if route == "remap" else None
    async with _mounted_athena_app(tmp_path, keymap=keymap) as (app, ctx, page, _client, pilot):
        await page.results.load("history-primary", from_history=True)
        await page.select_view("results")
        await pilot.pause()
        await focus_and_settle(app.query_one("#athena-results-table"))
        if route == "palette":
            await pilot.press("colon", *"Export Athena results to a local file")
            await pilot.pause()
            assert [entry.id for entry in ctx.command_palette_vm.filtered_entries] == [
                "athena.export_results"
            ]
            await pilot.press("enter")
        else:
            await pilot.press("alt+z" if route == "remap" else "alt+x")
        await wait_until(
            lambda: isinstance(app.screen, AthenaExportModal), what="export action modal"
        )
        await pilot.press("escape")


async def test_scope_and_format_selectors_work_from_the_keyboard(tmp_path):
    """The app's priority Up, Down and Enter keys must reach the open lists."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        for selector, steps, expected in (
            ("#athena-export-scope", 1, "complete"),
            ("#athena-export-format", 2, "original"),
        ):
            select = modal.query_one(selector, Select)
            await focus_and_settle(select)
            await pilot.press("enter")
            await wait_until(lambda select=select: select.expanded, what=f"{selector} open")
            for _ in range(steps):
                await pilot.press("down")
            await pilot.press("enter")
            await wait_until(
                lambda select=select, expected=expected: (
                    not select.expanded and select.value == expected
                ),
                what=f"{selector} set to {expected}",
            )
        await pilot.press("escape")


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_export_controls_fit_small_terminal_and_focus_ring(tmp_path, size):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        await pilot.resize_terminal(*size)
        modal = await open_export(app, page, pilot)
        await review_export(modal, page, pilot, tmp_path / "fit.csv")
        page_widget = app.query_one(AthenaPage)
        assert any(
            slot == FocusSlot.ATHENA_EXPORT
            for slot, _widget in page_widget._active_surface_focus_targets()
        )
        for key in ("cancel", "review", "write"):
            button = modal.query_one(f"#athena-export-{key}")
            assert button.region.width > 0
            assert button.region.height == 3
            assert button.region.bottom <= size[1]
            assert button.region.right <= size[0]
        await pilot.press("escape")


async def test_a_refresh_during_dialog_teardown_finds_no_control_and_does_nothing(tmp_path):
    """Leaving the page removes the dialog's children one at a time.

    A refresh queued before could then find the dialog mounted with a control gone,
    and NoMatches ended the app.
    """
    async with _mounted_athena_app(tmp_path) as (app, _ctx, page, _client, pilot):
        modal = await open_export(app, page, pilot)
        await modal.query_one("#athena-export-replace-label").remove()
        assert modal.is_mounted

        modal._refresh()

        await pilot.press("escape")


@pytest.mark.parametrize("leave", [False, True])
async def test_cancel_or_leave_during_complete_export_never_publishes_partial_output(
    tmp_path, leave
):
    async with _mounted_athena_app(tmp_path) as (app, ctx, page, client, pilot):
        modal = await open_export(app, page, pilot)
        path = tmp_path / "partial.csv"
        modal.query_one("#athena-export-scope", Select).value = "complete"
        await review_export(modal, page, pilot, path)
        entered, closed = asyncio.Event(), asyncio.Event()

        async def blocked(_execution_id, *, start_token=None):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        client.get_results_page = blocked
        await focus_and_settle(modal.query_one("#athena-export-write"))
        await pilot.press("enter")
        await asyncio.wait_for(entered.wait(), EVENT_TIMEOUT_SECONDS)
        if leave:
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
        else:
            await pilot.press("escape")
        await asyncio.wait_for(closed.wait(), EVENT_TIMEOUT_SECONDS)
        await wait_until(lambda: not page.exports.busy, what="export cancellation drained")
        assert not path.exists()
        assert not list(tmp_path.glob(".aws-tui-export-*"))
        assert client.start_calls == []
        if not leave:
            await pilot.press("escape")


async def test_protected_real_connection_allows_read_only_complete_export(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        '[connections.synthetic]\nkind="aws"\nprofile="synthetic"\nregion="us-east-1"\nprotected=true\n[defaults]\nconnection="synthetic"\n'
    )
    aws_config = tmp_path / "aws-config"
    aws_config.write_text("[profile synthetic]\nregion=us-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "absent"))
    client = PageClient(connection_name="synthetic", region="us-east-1")
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    ctx.registry.get("s3")._s3_fs_factory = lambda _connection: InMemoryFS()
    ctx.registry.get("athena")._client_factory = lambda _connection: client
    monkeypatch.setattr(
        ctx.aws_session, "probe_token", lambda _connection: TokenProbeResult(TokenState.CONNECTED)
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await open_service(ctx, pilot, "athena")
            page = ctx.root_vm.content_host.current
            assert ctx.root_vm.active_connection.protected
            modal = await open_export(app, page, pilot)
            modal.query_one("#athena-export-scope", Select).value = "complete"
            path = tmp_path / "protected.json"
            modal.query_one("#athena-export-format", Select).value = "json"
            await review_export(modal, page, pilot, path)
            await focus_and_settle(modal.query_one("#athena-export-write"))
            await pilot.press("enter")
            await wait_until(lambda: page.exports.receipt is not None, what="protected read export")
            assert json.loads(path.read_text())["rows"] == [["1"]]
            assert client.start_calls == []
            await pilot.press("escape")
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()
