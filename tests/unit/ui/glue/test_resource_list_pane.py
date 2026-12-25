from __future__ import annotations

import pytest
from textual.app import App, ComposeResult
from textual.widgets import OptionList

from aws_tui.ui.widgets.glue.detail_rows import DetailRows, DetailValue, ResourceListPane
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    focus_and_settle,
    terminal_frame,
    wait_until,
)


class _ListApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.highlights: list[str | None] = []

    def compose(self) -> ComposeResult:
        yield ResourceListPane("tables", id="tables", empty_text="no tables")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.highlights.append(event.option.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_id", ["first", "second"])
async def test_projection_does_not_emit_selection_intent(selected_id: str) -> None:
    app = _ListApp()
    async with app.run_test() as pilot:
        pane = app.query_one(ResourceListPane)
        # Rendering must not enqueue a selection that can arrive after a newer
        # VM selection and replace it. Exercise initial and repeated projection.
        for state in (PaneState.IDLE, PaneState.LOADING, PaneState.IDLE):
            pane.replace(
                (("first", "First"), ("second", "Second")),
                selected_id=selected_id,
                state=state,
                error_text=None,
                has_more=False,
            )
            # Deliver all generated messages before asserting absence of intent.
            await pilot.pause()
            assert app.highlights == []
            if state is PaneState.IDLE:
                options = pane.option_list
                assert options.highlighted is not None
                assert options.get_option_at_index(options.highlighted).id == selected_id


@pytest.mark.asyncio
async def test_keyboard_highlight_still_emits_selection_intent() -> None:
    app = _ListApp()
    async with app.run_test() as pilot:
        pane = app.query_one(ResourceListPane)
        pane.replace(
            (("first", "First"), ("second", "Second")),
            selected_id="first",
            state=PaneState.IDLE,
            error_text=None,
            has_more=False,
        )
        # Isolate user input from projection messages in the unfixed baseline.
        await pilot.pause()
        app.highlights.clear()
        await focus_and_settle(pane.option_list)
        await pilot.press("down")
        await wait_until(
            lambda: app.highlights == ["second"],
            what="keyboard navigation to dispatch the second table selection",
        )
        # Deliver any extra messages before checking the exact dispatch count.
        await pilot.pause()
        assert app.highlights == ["second"]


class _ListAndDetailApp(App[None]):
    def compose(self) -> ComposeResult:
        yield ResourceListPane("tables", id="tables", empty_text="no tables")
        yield DetailRows("detail", id="detail")


@pytest.mark.asyncio
async def test_list_labels_and_detail_rows_show_control_sequences_as_escapes() -> None:
    """A Glue name or detail value with ESC or an 8-bit CSI reached the terminal as written.

    A table name, a job error or a parameter could write a hyperlink, colour the
    screen or move the cursor. A detail value keeps its line breaks.
    """
    app = _ListAndDetailApp()
    async with app.run_test(size=(120, 30)):
        app.query_one(ResourceListPane).replace(
            (("hostile", DATA_CONTROL_SEQUENCES),),
            selected_id=None,
            state=PaneState.IDLE,
            error_text=None,
            has_more=False,
        )
        app.query_one(DetailRows).replace(
            (DetailValue(DATA_CONTROL_SEQUENCES, f"{DATA_CONTROL_SEQUENCES}\nnext line"),),
            state=PaneState.IDLE,
            error_text=None,
            empty_text="no detail",
        )
        options = app.query_one(ResourceListPane).option_list
        await wait_until(
            lambda: (
                options.option_count == 1
                and len(app.query(".glue-detail-row")) == 1
                and app.query_one(".glue-detail-row").region.height == 2
            ),
            what="the list and the two-line detail row painted",
        )
        frame = terminal_frame(app)

        assert_no_data_control_sequences(frame)
        assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 3
        assert "next line" in frame


@pytest.mark.asyncio
async def test_error_placeholders_show_control_sequences_as_escapes() -> None:
    """ESC and 8-bit CSI in an unexpected error reached the terminal in the list and detail.

    An unexpected error names what failed, such as a table or a job. The
    placeholder keeps its line breaks.
    """
    error = f"unexpected error: {DATA_CONTROL_SEQUENCES}\nnext line"
    app = _ListAndDetailApp()
    async with app.run_test(size=(120, 30)):
        app.query_one(ResourceListPane).replace(
            (),
            selected_id=None,
            state=PaneState.ERROR,
            error_text=error,
            has_more=False,
        )
        app.query_one(DetailRows).replace(
            (), state=PaneState.ERROR, error_text=error, empty_text="no detail"
        )
        options = app.query_one(ResourceListPane).option_list
        await wait_until(
            lambda: (
                options.option_count == 1
                and options.region.height > 0
                and any(p.region.height > 0 for p in app.query(".glue-detail-placeholder"))
            ),
            what="the list and detail placeholders painted",
        )
        frame = terminal_frame(app)

        assert_no_data_control_sequences(frame)
        assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 2
        assert frame.count("next line") == 2
        assert "\\nnext line" not in frame
