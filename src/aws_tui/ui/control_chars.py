"""Show control characters in data as visible, inert text."""

from __future__ import annotations

import re

# Textual removes only BEL, BS, VT, FF and CR from Content and Rich Text, and its
# Log replaces only U+0000-U+0014. ESC, the other C0 controls, DEL and the 8-bit
# C1 controls reach the terminal as written, so a value could start an escape
# sequence: write a hyperlink, set the window title or move the cursor.
_CONTROLS = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f]")
_ESCAPES: dict[int, str] = {
    code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != 0x09
}
_ESCAPES |= {0x0A: "\\n", 0x0D: "\\r"}
_ESCAPES_KEEPING_NEWLINES = {code: text for code, text in _ESCAPES.items() if code != 0x0A}


def escape_controls(text: str, *, keep_newlines: bool = False) -> str:
    """Return ``text`` with each C0 control, DEL and C1 control shown as an escape.

    The escapes are the ones Quick Look shows (``domain.preview.safe_text``):
    ``\\n``, ``\\r`` and ``\\xNN``. A tab stays, because Textual expands it. With
    ``keep_newlines`` a newline stays a line break, for a widget that shows more
    than one line. Use this only where text is displayed: copy actions and view
    models keep the original value.
    """
    if text.isprintable() or _CONTROLS.search(text) is None:
        return text
    return text.translate(_ESCAPES_KEEPING_NEWLINES if keep_newlines else _ESCAPES)


def value_to_save(raw: str, shown: str) -> str:
    """Return what an editable field saves, given the raw value it was filled from.

    A field shows ``escape_controls(raw)``. While its text is still that display, the field
    saves ``raw``, so the escapes never reach the data. Once the user edits the text, it saves
    what they typed.
    """
    return raw if shown == escape_controls(raw) else shown


__all__ = ["escape_controls", "value_to_save"]
