from __future__ import annotations

from functools import partial
from typing import Any, ClassVar

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.geometry import Offset, Region
from textual.widget import Widget
from textual.widgets import OptionList

from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.ui.widgets.glue.detail_rows import (
    DetailRows,
    DetailValue,
    ResourceListPane,
    display_time,
    display_value,
    state_placeholder,
)
from aws_tui.ui.widgets.glue.iceberg_view import GlueIcebergView
from aws_tui.ui.widgets.option_ids import PLACEHOLDER_OPTION_ID
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue.page_vm import GluePageVM

_ICEBERG_BELOW_HINT = "↓ Iceberg metadata"


def _supplement_value(
    label: str,
    count: str,
    *,
    state: PaneState,
    error_text: str | None,
    note: str | None = None,
) -> DetailValue:
    placeholder = state_placeholder(state, error_text=error_text, empty_text=count)
    value, classes = placeholder if placeholder is not None else (count, "")
    if placeholder is None and note is not None:
        value = f"{count} (incomplete: {note})"
    # Detail rows use the existing danger class; -error styles placeholders.
    return DetailValue(label, value, "-state-failed" if classes == "-error" else classes)


class _TableDetailRegion(Vertical):
    def scroll_to_region(self, region: Region, *args: Any, **kwargs: Any) -> Offset:
        # Textual scrolls only the focused control into view. For a control
        # of the Iceberg view, scroll in all of the view, so that its plan
        # shows and the plan gate admits the read. Keyboard focus asks for
        # this scroll; mouse focus does not, so a click does not move what is
        # under the pointer.
        try:
            view: GlueIcebergView | None = self.query_one(GlueIcebergView)
        except NoMatches:
            view = None
        if view is not None and view.display:
            whole = view.virtual_region_with_margin
            if whole.contains_region(region):
                region = whole
        return super().scroll_to_region(region, *args, **kwargs)


class GlueCatalogView(DeferredWorkerMixin, Widget):
    DEFAULT_CSS: ClassVar[str] = """
    GlueCatalogView {
        height: 1fr;
        layout: grid;
        grid-size: 3 1;
        grid-columns: 2fr 3fr 5fr;
        grid-rows: 1fr;
        grid-gutter: 0;
    }
    /* At 80x24 the region has 13 rows, too few for both panes. Then the
       region scrolls and no pane is taller than the region, so the wheel, or
       the keyboard focus on an Iceberg control, brings all of the Iceberg
       view, with its plan, into view. The scrollbar has no column: one more
       column makes the footer too narrow for the plan, and the plan gate
       refuses the read. A hint on the table detail border shows that the
       Iceberg view is below. */
    GlueCatalogView > #glue-table-detail-region {
        width: 1fr;
        height: 1fr;
        layout: vertical;
        overflow-y: auto;
        scrollbar-size-vertical: 0;
    }
    GlueCatalogView > #glue-table-detail-region > #glue-table-detail-pane {
        width: 1fr;
        height: 2fr;
        min-height: 6;
        max-height: 100%;
    }
    GlueCatalogView > #glue-table-detail-region > #glue-iceberg-view {
        max-height: 100%;
    }
    """

    def __init__(self, vm: GluePageVM, *, id: str | None = None) -> None:
        super().__init__(id=id, classes="glue-service-view")
        self._page_vm = vm
        self._vm = vm.catalog
        self._sub: DisposableBase | None = None

    def compose(self) -> ComposeResult:
        yield ResourceListPane(
            "databases",
            id="glue-databases-pane",
            empty_text="no databases",
        )
        yield ResourceListPane(
            "tables",
            id="glue-tables-pane",
            empty_text="no tables",
        )
        with _TableDetailRegion(id="glue-table-detail-region"):
            yield DetailRows("table detail", id="glue-table-detail-pane")
            yield GlueIcebergView(self._vm.iceberg, id="glue-iceberg-view")

    def on_mount(self) -> None:
        self._refresh_all()
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_changed)
        region = self.query_one("#glue-table-detail-region", _TableDetailRegion)
        self.watch(region, "scroll_y", self._schedule_scroll_hint)
        self.watch(region, "virtual_size", self._schedule_scroll_hint)

    def _schedule_scroll_hint(self) -> None:
        # The region sets its virtual size before its container size, so read
        # the geometry after this update.
        self.call_later(self._update_scroll_hint)

    def _update_scroll_hint(self) -> None:
        try:
            region = self.query_one("#glue-table-detail-region", _TableDetailRegion)
            detail = self.query_one("#glue-table-detail-pane", DetailRows)
            view = self.query_one(GlueIcebergView)
        except NoMatches:
            return
        more_below = view.display and region.scroll_offset.y < region.max_scroll_y
        hint = _ICEBERG_BELOW_HINT if more_below else None
        if detail.border_subtitle != hint:
            detail.border_subtitle = hint

    def on_unmount(self) -> None:
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    def on_option_list_option_highlighted(
        self,
        event: OptionList.OptionHighlighted,
    ) -> None:
        option_id = event.option.id
        if option_id is None or option_id == PLACEHOLDER_OPTION_ID:
            return
        if event.option_list.id == "glue-databases-pane-options":
            if option_id != self._vm.selected_database_name:
                self._run_lifecycle_worker(
                    partial(self._page_vm.select_database, option_id),
                    group="glue-select-database",
                )
        elif (
            event.option_list.id == "glue-tables-pane-options"
            and option_id != self._vm.selected_table_name
        ):
            self._run_lifecycle_worker(
                partial(self._page_vm.select_table, option_id),
                group="glue-select-table",
            )

    def query_in_athena(self) -> bool:
        databases = self.query_one("#glue-databases-pane", ResourceListPane).option_list
        tables = self.query_one("#glue-tables-pane", ResourceListPane).option_list
        if databases.highlighted is None or tables.highlighted is None:
            return False
        database = databases.get_option_at_index(databases.highlighted).id
        table = tables.get_option_at_index(tables.highlighted).id
        if database != self._vm.selected_database_name or table is None:
            return False
        return self._page_vm.query_in_athena(table_name=table)

    def _on_vm_changed(self, _property_name: str) -> None:
        self.call_after_refresh(self._refresh_all)

    def _refresh_all(self) -> None:
        try:
            databases = self.query_one("#glue-databases-pane", ResourceListPane)
            tables = self.query_one("#glue-tables-pane", ResourceListPane)
            detail = self.query_one("#glue-table-detail-pane", DetailRows)
        except NoMatches:
            return
        try:
            databases.replace(
                tuple((row.ref.database_name, row.ref.database_name) for row in self._vm.databases),
                selected_id=self._vm.selected_database_name,
                state=self._vm.databases_state,
                error_text=self._vm.databases_error_text,
                has_more=self._vm.has_more_databases,
                limit_reached=self._vm.database_limit_reached,
            )
            tables.replace(
                tuple(
                    (
                        row.ref.table_name,
                        f"{row.ref.table_name}  {display_value(row.table_type)}",
                    )
                    for row in self._vm.tables
                ),
                selected_id=self._vm.selected_table_name,
                state=self._vm.tables_state,
                error_text=self._vm.tables_error_text,
                has_more=self._vm.has_more_tables,
                limit_reached=self._vm.table_limit_reached,
            )
            detail.replace(
                self._detail_values(),
                state=self._vm.detail_state,
                error_text=self._vm.detail_error_text,
                empty_text="select a table",
            )
        except NoMatches:
            return

    def _detail_values(self) -> tuple[DetailValue, ...]:
        detail = self._vm.table_detail
        if detail is None:
            return ()
        rows = [
            DetailValue("Database", detail.summary.ref.database_name),
            DetailValue("Table", detail.summary.ref.table_name),
            DetailValue("Type", display_value(detail.summary.table_type)),
            DetailValue("Format", detail.table_format.value),
            DetailValue("Classification", display_value(detail.classification)),
            DetailValue("Location", display_value(detail.storage.location)),
            DetailValue("Owner", display_value(detail.summary.owner)),
            DetailValue("Updated", display_time(detail.summary.updated_at)),
            DetailValue("Columns", str(len(detail.columns))),
        ]
        for column in detail.columns:
            marker = "partition" if column.partition_key else "column"
            rows.append(DetailValue(marker, f"{column.name}: {column.type_name}"))
        partition_count = str(len(self._vm.partitions))
        if self._vm.partition_limit_reached:
            partition_count += " (safety limit)"
        elif self._vm.has_more_partitions:
            partition_count += " (more available)"
        rows.append(
            _supplement_value(
                "Partitions",
                partition_count,
                state=self._vm.partitions_state,
                error_text=self._vm.partitions_error_text,
            )
        )
        for partition in self._vm.partitions:
            rows.append(DetailValue("partition", " / ".join(partition.values)))
        rows.append(
            _supplement_value(
                "Statistics",
                str(len(self._vm.column_statistics)),
                state=self._vm.statistics_state,
                error_text=self._vm.statistics_error_text,
                note=self._vm.statistics_incomplete_text,
            )
        )
        return tuple(rows)


__all__ = ["GlueCatalogView"]
