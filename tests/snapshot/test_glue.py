from __future__ import annotations

from pathlib import Path

import pytest

from aws_tui.infra.duckdb import DuckDbOutcome, InMemoryDuckDb
from aws_tui.vm.glue.page_vm import GlueView
from tests.snapshot.apps.glue import GluePageApp
from tests.snapshot.conftest import THEMES

WIDE = (150, 44)
COMPACT = (100, 30)
NARROW = (80, 24)


@pytest.mark.parametrize("theme", THEMES)
def test_glue_catalog_populated_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(GluePageApp(theme=theme), terminal_size=WIDE)


@pytest.mark.parametrize("theme", THEMES)
def test_glue_jobs_populated_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(GluePageApp(theme=theme, view="jobs"), terminal_size=WIDE)


@pytest.mark.parametrize("theme", THEMES)
def test_glue_crawlers_populated_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(GluePageApp(theme=theme, view="crawlers"), terminal_size=WIDE)


@pytest.mark.parametrize("theme", THEMES)
def test_glue_catalog_forbidden_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme=theme, fixture="forbidden"),
        terminal_size=WIDE,
    )


@pytest.mark.parametrize("theme", THEMES)
def test_glue_catalog_empty_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme=theme, fixture="empty"),
        terminal_size=WIDE,
    )


@pytest.mark.parametrize("theme", THEMES)
def test_glue_iceberg_snapshots_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme=theme, fixture="iceberg"),
        terminal_size=WIDE,
    )


@pytest.mark.parametrize(
    "iceberg_view",
    ["history", "manifests", "files", "partitions", "refs"],
)
def test_glue_iceberg_metadata_snapshot(iceberg_view: str, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(
            theme="carbon",
            fixture="iceberg",
            iceberg_view=iceberg_view,
        ),
        terminal_size=WIDE,
    )


def test_glue_iceberg_narrow_snapshot(snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme="carbon", fixture="iceberg"),
        terminal_size=NARROW,
    )


def test_glue_iceberg_table_focus_snapshot(snap_compare) -> None:
    app = GluePageApp(theme="carbon", fixture="iceberg")
    assert snap_compare(
        app,
        terminal_size=WIDE,
        run_before=app.focus_iceberg_table,
    )


def test_glue_iceberg_preview_loaded_snapshot(snap_compare) -> None:
    app = GluePageApp(
        theme="carbon",
        fixture="iceberg",
        duckdb_port=InMemoryDuckDb(
            columns=("event_id", "event_name"),
            rows=(("8821", "click"), ("8822", "view")),
        ),
    )
    assert snap_compare(app, terminal_size=WIDE, run_before=app.open_preview_tab)


def test_glue_iceberg_preview_empty_snapshot(snap_compare) -> None:
    app = GluePageApp(
        theme="carbon",
        fixture="iceberg",
        duckdb_port=InMemoryDuckDb(columns=("event_id", "event_name"), rows=()),
    )
    assert snap_compare(app, terminal_size=WIDE, run_before=app.open_preview_tab)


def test_glue_iceberg_preview_engine_missing_snapshot(snap_compare) -> None:
    app = GluePageApp(
        theme="carbon",
        fixture="iceberg",
        duckdb_port=InMemoryDuckDb(outcome=DuckDbOutcome.ENGINE_MISSING),
    )
    assert snap_compare(app, terminal_size=WIDE, run_before=app.open_preview_tab)


@pytest.mark.parametrize("view", ["catalog", "jobs", "crawlers"])
def test_glue_service_narrow_snapshot(view: GlueView, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme="carbon", view=view),
        terminal_size=NARROW,
    )


def test_glue_open_context_picker_snapshot(snap_compare) -> None:
    app = GluePageApp(
        theme="carbon",
        view="jobs",
        show_legend=True,
    )
    assert snap_compare(
        app,
        terminal_size=WIDE,
        run_before=app.open_run_state_picker_with_geometry_check,
    )


@pytest.mark.parametrize("theme", THEMES)
def test_glue_focused_tab_snapshot(theme: str, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme=theme, focus_tabs=True),
        terminal_size=WIDE,
    )


def test_glue_open_context_picker_narrow_snapshot(snap_compare) -> None:
    app = GluePageApp(theme="carbon", view="jobs", show_legend=True)
    assert snap_compare(
        app,
        terminal_size=NARROW,
        run_before=app.open_run_state_picker_with_geometry_check,
    )


@pytest.mark.parametrize(
    ("view", "fixture"),
    [
        ("catalog", "populated"),
        ("jobs", "populated"),
        ("crawlers", "populated"),
        ("catalog", "forbidden"),
        ("catalog", "empty"),
    ],
)
def test_glue_compact_snapshot(view: str, fixture: str, snap_compare) -> None:
    assert snap_compare(
        GluePageApp(theme="carbon", view=view, fixture=fixture),
        terminal_size=COMPACT,
    )


# The guards read the raw SVG. Markup such as viewBox= and y="343.1" holds short
# strings like "43" and "view" in every golden, so a guard for one matches the
# text node of its cell, for example ">&#160;43&#160;".
def _snapshot(test_name: str, theme: str | None = None) -> str:
    suffix = f"[{theme}]" if theme is not None else ""
    path = Path(__file__).parent / "__snapshots__" / "test_glue" / f"{test_name}{suffix}.raw"
    assert path.is_file(), f"missing snapshot {path.name}; run --snapshot-update"
    return path.read_text()


def test_glue_overlay_and_focus_snapshot_content_guards() -> None:
    focused = _snapshot("test_glue_iceberg_table_focus_snapshot")
    assert "analytics-prod·us-west-2" in focused
    assert "Iceberg&#160;metadata" in focused
    assert "Snapshot" in focused
    assert ">&#160;43&#160;" in focused

    for test_name in (
        "test_glue_open_context_picker_snapshot",
        "test_glue_open_context_picker_narrow_snapshot",
    ):
        opened = _snapshot(test_name)
        assert "All&#160;states" in opened
        assert "Stopped" in opened
        assert "Commands" in opened

    narrow = _snapshot("test_glue_open_context_picker_narrow_snapshot")
    assert "[:]" in narrow
    assert "more" in narrow
    assert "[q]" in narrow
    assert "quit" in narrow


@pytest.mark.parametrize("theme", THEMES)
def test_glue_snapshot_content_guards(theme: str) -> None:
    catalog = _snapshot("test_glue_catalog_populated_snapshot", theme)
    jobs = _snapshot("test_glue_jobs_populated_snapshot", theme)
    crawlers = _snapshot("test_glue_crawlers_populated_snapshot", theme)
    forbidden = _snapshot("test_glue_catalog_forbidden_snapshot", theme)
    empty = _snapshot("test_glue_catalog_empty_snapshot", theme)

    source = "analytics-prod·us-west-2"
    assert source in catalog
    assert "&#160;AWS&#160;source&#160;" in catalog
    assert "&#160;AWS&#160;context&#160;" not in catalog
    assert "&#160;Views&#160;" not in catalog
    assert "analytics" in catalog
    assert "events" in catalog
    assert "s3://warehouse/analytics/events/" in catalog
    assert "nightly" in jobs
    assert "RUNNING" in jobs
    assert "ready-crawler" in crawlers
    assert "READY" in crawlers
    assert "permission&#160;denied&#160;by&#160;Lake" in forbidden
    assert "events" not in forbidden
    assert "no&#160;databases" in empty
    assert "events" not in empty

    snapshots = _snapshot("test_glue_iceberg_snapshots_snapshot", theme)
    assert "Snaps" in snapshots
    assert "Snapshot" in snapshots
    assert ">&#160;43&#160;" in snapshots
    assert "append" in snapshots

    focused = _snapshot("test_glue_focused_tab_snapshot", theme)
    assert source in focused
    for tab in ("1&#160;catalog", "2&#160;jobs", "3&#160;crawlers"):
        assert tab in focused
    assert "events" in focused
    assert "s3://warehouse/analytics/events/" in focused


def test_glue_compact_and_narrow_snapshot_content_guards() -> None:
    def compact(view: str, fixture: str) -> str:
        return _snapshot(f"test_glue_compact_snapshot[{view}-{fixture}]")

    catalog = compact("catalog", "populated")
    assert "analytics-prod·us-west-2" in catalog
    assert "1&#160;catalog" in catalog
    assert "EXTERNAL_TABLE" in catalog
    assert "s3://warehouse/analytics/events/" in catalog
    jobs = compact("jobs", "populated")
    assert "nightly" in jobs
    assert "RUNNING" in jobs
    assert "jr-20260725" in jobs
    crawlers = compact("crawlers", "populated")
    assert "ready-crawler" in crawlers
    assert "running-crawler" in crawlers
    assert "READY" in crawlers
    forbidden = compact("catalog", "forbidden")
    assert "permission&#160;denied" in forbidden
    assert "events" not in forbidden
    empty = compact("catalog", "empty")
    assert "no&#160;databases" in empty
    assert "events" not in empty

    narrow_jobs = _snapshot("test_glue_service_narrow_snapshot[jobs]")
    assert "nightly" in narrow_jobs
    assert "RUNNING" in narrow_jobs
    assert "GlueRole" in narrow_jobs
    narrow_crawlers = _snapshot("test_glue_service_narrow_snapshot[crawlers]")
    assert "ready-crawler" in narrow_crawlers
    assert "READY" in narrow_crawlers
    assert "CrawlerRole" in narrow_crawlers


def test_glue_iceberg_metadata_content_guards() -> None:
    history = _snapshot("test_glue_iceberg_metadata_snapshot[history]")
    manifests = _snapshot("test_glue_iceberg_metadata_snapshot[manifests]")
    files = _snapshot("test_glue_iceberg_metadata_snapshot[files]")
    partitions = _snapshot("test_glue_iceberg_metadata_snapshot[partitions]")
    refs = _snapshot("test_glue_iceberg_metadata_snapshot[refs]")

    assert "Ancestor" in history
    assert "manifest-0.avro" in manifests
    assert "a.parquet" in files
    assert "day=2026-07-28" in partitions
    assert "BRANCH" in refs
    assert "86400000" in refs

    narrow = _snapshot("test_glue_iceberg_narrow_snapshot")
    for label in ("Snaps", "Hist", "Mnfst", "Files", "Parts", "Refs"):
        assert label in narrow


def test_glue_iceberg_preview_content_guards() -> None:
    # The shared footer is visible alongside the preview body and controls.
    loaded = _snapshot("test_glue_iceberg_preview_loaded_snapshot")
    assert "Peek" in loaded
    assert "event_id" in loaded
    assert "event_name" in loaded
    assert "8821" in loaded
    assert "2&#160;rows&#160;·&#160;limit&#160;100" in loaded
    assert "click" in loaded
    assert "8822" in loaded
    assert ">&#160;view&#160;" in loaded

    empty = _snapshot("test_glue_iceberg_preview_empty_snapshot")
    assert "Peek" in empty
    assert "event_id" in empty
    assert "event_name" in empty
    assert "8821" not in empty
    assert "click" not in empty

    missing = _snapshot("test_glue_iceberg_preview_engine_missing_snapshot")
    assert "Peek" in missing
    assert "pip" in missing
    assert "install" in missing
    assert "duckdb" in missing


def test_glue_narrow_catalog_keeps_table_type_on_its_resource_row() -> None:
    catalog = _snapshot("test_glue_service_narrow_snapshot[catalog]")
    sessions_row = next(line for line in catalog.splitlines() if ">sessions" in line)
    assert "EXTERNAL_TA" in sessions_row


def test_glue_iceberg_truncated_coverage_snapshot(snap_compare) -> None:
    app = GluePageApp(theme="carbon", fixture="iceberg", coverage_fixture=True)
    assert snap_compare(app, terminal_size=WIDE, run_before=app.reveal_cached_metadata)


def test_glue_iceberg_coverage_footer_content_guards() -> None:
    truncated = _snapshot("test_glue_iceberg_truncated_coverage_snapshot")
    assert "100&#160;visible&#160;·&#160;100&#160;fetched" in truncated
    assert "truncated&#160;snapshots" in truncated
    assert "more&#160;available" not in truncated
    assert "metadata&#160;row&#160;limit&#160;100" in truncated
    narrow = _snapshot("test_glue_iceberg_narrow_snapshot")
    assert "unknown&#160;snapshots" in narrow
    assert "metadata&#160;row&#160;limit&#160;100" in narrow


@pytest.mark.parametrize("terminal_size", [(80, 24), (120, 40)])
def test_iceberg_current_files_with_historical_snapshot_pinned(
    terminal_size, snap_compare, monkeypatch
):
    from textual.widgets import Button, TextArea

    from aws_tui.vm.file_manager.pane_vm import PaneState
    from aws_tui.vm.glue import iceberg_vm
    from tests.helpers import wait_until
    from tests.unit.vm.glue.test_iceberg_vm import NOW

    app = GluePageApp(theme="carbon", fixture="iceberg")
    # The page shows through the dialog's dimmed backdrop; an animation still running
    # behind it changed one colour by a unit now and then.
    app.animation_level = "none"

    async def inspect_current(pilot):
        await pilot.pause()
        table = app.query_one("#glue-iceberg-table")
        table.focus()
        await pilot.press("down", "down")
        await wait_until(
            lambda: app._vm.catalog.iceberg.selected_snapshot_id == 41,
            what="older snapshot selected",
        )
        await pilot.click("#glue-iceberg-info")
        await pilot.press("down", "enter", "escape")
        assert app._vm.catalog.iceberg.comparison_snapshot_id == 41
        # A fixed synthetic fetch time makes this rendering fixture deterministic.
        # Live observation-time ownership is covered in the VM cancellation tests.
        monkeypatch.setattr(iceberg_vm, "_now", lambda: NOW)
        await pilot.click("#glue-iceberg-tab-files")
        await wait_until(
            lambda: app._vm.catalog.iceberg.state is PaneState.IDLE, what="current files loaded"
        )
        await pilot.pause()
        await pilot.click("#glue-iceberg-info")
        text = app.screen.query_one(TextArea).text
        assert "CURRENT observations: files" in text
        assert "Historical snapshot A: 41" in text
        assert "not files/partitions reconstructed for snapshot A" in text
        # A clicked button keeps its pressed style for 0.2 s, and it shows through
        # the dialog's backdrop: under load the capture caught it mid-animation.
        base = app.screen_stack[0]
        await wait_until(
            lambda: not any(button.has_class("-active") for button in base.query(Button)),
            what="button press animations finished",
        )

    assert snap_compare(app, terminal_size=terminal_size, run_before=inspect_current)
