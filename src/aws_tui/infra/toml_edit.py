"""Change single values of a TOML file and leave the rest of its text alone.

``config.toml`` is edited by hand as well as by the app, so a save must not drop the user's
comments and layout. This edits whole lines and knows nothing about TOML beyond what ``tomllib``
tells it, which is enough for the layout the docs show: one ``[table]`` per header line and one
``key = value`` per line. Other layouts (inline tables, dotted keys, values over several lines)
are not understood. The caller must therefore parse the result and compare it with what it meant
to write before using it.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from typing import Any

import tomli_w

TablePath = tuple[str, ...]


def edit_toml(
    text: str,
    before: Mapping[TablePath, Mapping[str, Any]],
    after: Mapping[TablePath, Mapping[str, Any]],
    defaults: Mapping[str, Any],
) -> str:
    """Return ``text`` with the differences between ``before`` and ``after`` applied.

    A table missing from ``after`` is removed with its own comments. So is the line of a key
    missing from ``after``, unless it has a comment to keep and ``defaults`` gives the value that
    means the same as no line.
    """
    eol = "\r\n" if "\r\n" in text else "\n"
    # Not ``splitlines``: it also splits at characters that TOML allows inside a comment.
    lines = [line for line in re.split(r"(?<=\n)", text) if line]
    for path in (path for path in before if path not in after):
        _remove_table(lines, path, eol)
    for path, values in after.items():
        old = before.get(path, {})
        changed = {key: value for key, value in values.items() if old.get(key) != value}
        cleared = [key for key in old if key not in values]
        if changed or cleared or path not in before:
            _edit_table(lines, path, changed, cleared, defaults, eol)
    return "".join(lines)


def _parse_line(line: str) -> dict[str, Any] | None:
    """Parse one line as a complete TOML document, or return ``None``."""
    try:
        return tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None


def _header(line: str) -> TablePath | None:
    """Return the path that a ``[table]`` line opens."""
    if not line.lstrip().startswith("["):
        return None
    table: Any = _parse_line(line)
    if table is None:
        return None
    path: list[str] = []
    while isinstance(table, dict) and table:
        key, table = next(iter(table.items()))
        path.append(key)
    return tuple(path)


def _find_table(lines: list[str], path: TablePath) -> tuple[int, int] | None:
    """Return the header line of ``path`` and the line after its last one."""
    headers = [(index, found) for index, line in enumerate(lines) if (found := _header(line))]
    for position, (start, found) in enumerate(headers):
        if found == path:
            following = headers[position + 1 : position + 2]
            return start, following[0][0] if following else len(lines)
    return None


def _is_trivia(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _end_of_values(lines: list[str], start: int, end: int) -> int:
    """Return the line after the last value, before any trailing comments and blank lines."""
    while end > start + 1 and _is_trivia(lines[end - 1]):
        end -= 1
    return end


def _remove_table(lines: list[str], path: TablePath, eol: str) -> None:
    found = _find_table(lines, path)
    if found is None:
        return
    start, end = found
    # Comments up to the first blank line after the values belong to this table. Later ones, and
    # ones that run up to the next header without a blank line, describe what follows.
    values_end = _end_of_values(lines, start, end)
    blank = next((i for i in range(values_end, end) if not lines[i].strip()), None)
    if blank is not None:
        end = blank + 1
    elif end < len(lines):
        end = values_end
    heading = start
    while heading > 0 and lines[heading - 1].lstrip().startswith("#"):
        heading -= 1
    if heading > 0 or start == 0:
        del lines[heading:end]
        return
    # A comment that opens the file may describe the whole file, so it stays. The blank line keeps
    # it from becoming the heading of the next table.
    del lines[start:end]
    if start < len(lines) and lines[start].strip():
        lines.insert(start, eol)


def _edit_table(
    lines: list[str],
    path: TablePath,
    changed: Mapping[str, Any],
    cleared: list[str],
    defaults: Mapping[str, Any],
    eol: str,
) -> None:
    found = _find_table(lines, path)
    if found is None:
        table: dict[str, Any] = dict(changed)
        for name in reversed(path):
            table = {name: table}
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += eol
        if lines and lines[-1].strip():
            lines.append(eol)
        lines.extend(line + eol for line in tomli_w.dumps(table).rstrip("\n").split("\n"))
        return
    start, end = found
    updates = dict(changed)
    for index in range(end - 1, start, -1):
        parsed = _parse_line(lines[index])
        if not parsed:
            continue
        key = next(iter(parsed))
        value_end = _value_end(lines[index], parsed)
        if key in updates:
            lines[index] = _with_value(lines[index], value_end, key, updates.pop(key))
        elif key in cleared and key in defaults and lines[index][value_end:].strip():
            lines[index] = _with_value(lines[index], value_end, key, defaults[key])
        elif key in cleared:
            del lines[index]
            end -= 1
    at = _end_of_values(lines, start, end)
    if updates and not lines[at - 1].endswith("\n"):
        lines[at - 1] += eol
    lines[at:at] = [f"{_assignment(key, value)}{eol}" for key, value in updates.items()]


def _assignment(key: str, value: Any) -> str:
    return tomli_w.dumps({key: value}).rstrip("\n")


def _value_end(line: str, parsed: dict[str, Any]) -> int:
    """Return where the value of a ``key = value`` line ends, before any comment.

    The comment starts at the first '#' that can be cut off without changing what the line means;
    a '#' inside a string cannot.
    """
    cuts = (match.start() for match in re.finditer("#", line))
    cut = next((cut for cut in cuts if _parse_line(line[:cut]) == parsed), len(line))
    return len(line[:cut].rstrip())


def _with_value(line: str, value_end: int, key: str, value: Any) -> str:
    """Replace the value of a ``key = value`` line and keep its indent and trailing comment."""
    indent = line[: len(line) - len(line.lstrip())]
    return f"{indent}{_assignment(key, value)}{line[value_end:]}"


__all__ = ["TablePath", "edit_toml"]
