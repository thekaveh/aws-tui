"""Make plain text safe to show where Textual reads a string as markup."""

from __future__ import annotations


def escape_markup(text: str) -> str:
    """Return ``text`` as Textual markup that shows every character as it is.

    ``rich.markup.escape`` and ``textual.markup.escape`` escape ``[`` only before a
    lowercase letter, ``#``, ``/`` or ``@``. Textual markup also reads ``[Draft]``,
    ``[_old]``, ``[$HOME]`` and ``[WIP v2]`` as tags, so those vanished. This escapes
    every ``[``. In Textual markup a backslash escapes only the ``[`` after it, so no
    other backslash is changed.
    """
    return text.replace("[", "\\[")


__all__ = ["escape_markup"]
