"""Control characters in data are shown as escapes, never written to the terminal."""

from __future__ import annotations

import pytest

from aws_tui.domain.preview import safe_text
from aws_tui.ui.control_chars import escape_controls
from tests.helpers import DATA_CONTROL_SEQUENCES, DATA_CONTROL_SEQUENCES_SHOWN


@pytest.mark.parametrize("text", ["", "plain name.txt", "tab\tkept", "雪 é [b]x[/b] \\x1b"])
def test_text_without_control_characters_is_unchanged(text: str) -> None:
    assert escape_controls(text) == text


def test_control_sequences_in_data_are_shown_as_escapes() -> None:
    assert escape_controls(DATA_CONTROL_SEQUENCES) == DATA_CONTROL_SEQUENCES_SHOWN


@pytest.mark.parametrize("code", [*range(0x20), *range(0x7F, 0xA0)])
def test_every_c0_del_and_c1_control_except_tab_is_escaped_as_quick_look_does(code: int) -> None:
    char = chr(code)
    if char == "\t":
        assert escape_controls(char) == "\t"
        return
    assert escape_controls(char) == safe_text(char)[0]


def test_a_multi_line_widget_keeps_its_line_breaks_and_escapes_the_rest() -> None:
    assert escape_controls("one\ntwo\r\n\x1b", keep_newlines=True) == "one\ntwo\\r\n\\x1b"
    assert escape_controls("one\ntwo") == "one\\ntwo"
