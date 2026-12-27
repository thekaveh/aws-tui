"""Historical browser text preserves observed bucket state on empty history."""

from types import SimpleNamespace

import pytest

from aws_tui.domain.s3_versions import BucketVersioning, S3VersionListing
from aws_tui.ui.widgets.s3_versions import version_text


@pytest.mark.parametrize(
    ("state", "notice"),
    [
        (BucketVersioning.UNVERSIONED, "Bucket versioning has never been enabled."),
        (BucketVersioning.SUSPENDED, "Bucket versioning is suspended."),
        (BucketVersioning.UNAVAILABLE, "Bucket versioning state is unavailable: access denied."),
    ],
)
def test_empty_history_retains_bucket_state_notice(state, notice):
    model = SimpleNamespace(
        prefix_label="s3://bucket/prefix/",
        selected=None,
        error_text="",
        listing=S3VersionListing("bucket", "prefix/deleted", (), state, notice),
    )
    text = version_text(model)
    assert notice in text
    assert "No retained versions" in text
    assert "Enter an exact key or select a version" not in text


def _painted(widget) -> str:
    """The text the widget paints, line by line."""
    return "".join(
        segment.text for y in range(widget.size.height) for segment in widget.render_line(y)
    )


async def test_version_ids_status_and_destination_scope_show_control_sequences_as_escapes():
    """ESC and 8-bit CSI in a version ID, an S3 folder or a local folder reached the terminal.

    The status line names the source prefix and the destination prompt names its
    folder. The read-only detail keeps the raw values for copying.
    """
    from datetime import UTC, datetime

    import reactivex.subject as rxs
    from textual.app import App
    from textual.widgets import DataTable, Static

    from aws_tui.domain.filesystem import PathRef
    from aws_tui.domain.s3_versions import S3ObjectVersion
    from aws_tui.ui.widgets.s3_versions import S3VersionsModal, VersionDestinationModal
    from tests.helpers import (
        DATA_CONTROL_SEQUENCES,
        DATA_CONTROL_SEQUENCES_SHOWN,
        assert_no_data_control_sequences,
        terminal_frame,
        wait_until,
    )

    key = f"{DATA_CONTROL_SEQUENCES}/a.txt"
    version = S3ObjectVersion(
        PathRef(("bucket", DATA_CONTROL_SEQUENCES, "a.txt")),
        "bucket",
        key,
        DATA_CONTROL_SEQUENCES,
        datetime(2026, 10, 21, tzinfo=UTC),
        7,
        True,
        False,
    )

    async def nothing() -> None:
        return None

    model = SimpleNamespace(
        key="",
        listing=S3VersionListing(
            "bucket", key, (version,), BucketVersioning.ENABLED, "Bucket versioning is enabled."
        ),
        selected=version,
        details=None,
        detail_error="",
        error_text="",
        busy=False,
        state="ready",
        prefix_label=f"s3://bucket/{DATA_CONTROL_SEQUENCES}/",
        on_property_changed=rxs.Subject(),
        select_version=lambda _index: None,
        set_key=lambda _value: None,
        load=nothing,
        shutdown=nothing,
        close=lambda: None,
        dispose=lambda: None,
    )
    app = App()
    async with app.run_test(size=(160, 45)):
        browser = S3VersionsModal(model, local_scope=None, submit=lambda _mode, _value: None)
        await app.push_screen(browser)
        table = browser.query_one(DataTable)
        status = browser.query_one(".versions-status", Static)
        await wait_until(
            lambda: table.row_count == 1 and "ready" in _painted(status),
            what="version row and status painted",
        )
        assert_no_data_control_sequences(_painted(table))
        assert table.get_row_at(0)[0].plain == DATA_CONTROL_SEQUENCES_SHOWN
        assert_no_data_control_sequences(_painted(status))
        assert f"ready · s3://bucket/{DATA_CONTROL_SEQUENCES_SHOWN}/" in _painted(status)
        app.pop_screen()

        prompt = VersionDestinationModal(
            mode="download", scope=f"/tmp/{DATA_CONTROL_SEQUENCES}", value="a.txt"
        )
        await app.push_screen(prompt)
        await wait_until(
            lambda: all(s.region.width > 0 for s in prompt.query(Static)),
            what="destination prompt laid out",
        )
        frame = terminal_frame(app)
        assert_no_data_control_sequences(frame)
        assert f"/tmp/{DATA_CONTROL_SEQUENCES_SHOWN}" in frame


async def test_destination_prompt_shows_escapes_and_saves_the_raw_name_unless_edited():
    """A download name with ESC and 8-bit CSI is shown escaped, and saved raw unless the user edits it."""
    from textual.app import App
    from textual.widgets import Input

    from aws_tui.ui.control_chars import escape_controls
    from aws_tui.ui.widgets.s3_versions import VersionDestinationModal
    from tests.helpers import DATA_CONTROL_SEQUENCES, wait_until

    raw = f"{DATA_CONTROL_SEQUENCES}.txt"
    results: list[str | None] = []
    app = App()
    async with app.run_test(size=(120, 40)):
        prompt = VersionDestinationModal(mode="download", scope="/tmp", value=raw)
        await app.push_screen(prompt, callback=results.append)
        field = prompt.query_one(Input)
        assert field.value == escape_controls(raw)
        prompt.action_submit()
        await wait_until(lambda: results != [], what="unedited destination submitted")
        assert results == [raw]

        prompt = VersionDestinationModal(mode="download", scope="/tmp", value=raw)
        await app.push_screen(prompt, callback=results.append)
        field = prompt.query_one(Input)
        field.value = "edited.txt"
        prompt.action_submit()
        await wait_until(lambda: len(results) == 2, what="edited destination submitted")
        assert results == [raw, "edited.txt"]


async def test_key_field_and_detail_text_show_escapes_and_commit_the_raw_key_unless_edited():
    import reactivex.subject as rxs
    from textual.app import App
    from textual.widgets import Input, TextArea

    from aws_tui.ui.control_chars import escape_controls
    from aws_tui.ui.widgets.s3_versions import S3VersionsModal
    from tests.helpers import (
        DATA_CONTROL_SEQUENCES,
        DATA_CONTROL_SEQUENCES_SHOWN,
        assert_no_data_control_sequences,
    )

    async def nothing() -> None:
        return None

    raw = f"{DATA_CONTROL_SEQUENCES}/a.txt"
    keys: list[str] = []
    model = SimpleNamespace(
        key=raw,
        listing=None,
        selected=None,
        details=None,
        detail_error="",
        error_text="",
        busy=False,
        state="ready",
        prefix_label=f"s3://bucket/{DATA_CONTROL_SEQUENCES}/",
        on_property_changed=rxs.Subject(),
        select_version=lambda _index: None,
        set_key=keys.append,
        load=nothing,
        shutdown=nothing,
        close=lambda: None,
        dispose=lambda: None,
    )
    app = App()
    async with app.run_test(size=(160, 45)):
        browser = S3VersionsModal(model, local_scope=None, submit=lambda _mode, _value: None)
        await app.push_screen(browser)
        field = browser.query_one("#s3-versions-key", Input)
        assert field.value == escape_controls(raw)
        assert_no_data_control_sequences(field.value)
        detail = browser.query_one(TextArea).text
        assert_no_data_control_sequences(detail)
        assert DATA_CONTROL_SEQUENCES_SHOWN in detail

        browser._commit_key()
        assert keys[-1] == raw
        field.value = "other/key.txt"
        browser._commit_key()
        assert keys[-1] == "other/key.txt"
