"""In-place ``config.toml`` edits: what the user wrote survives an in-app save."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aws_tui.infra import config_store as config_store_module
from aws_tui.infra.config_store import ConfigStore, ConnectionEntry

COMMENTED = """\
# My settings

[defaults]
connection = "sandbox"  # day to day

# Sandbox
[connections.sandbox]
kind = "aws"
profile = "sandbox#1"  # the '#' belongs to the name
protected = false  # flip before demos
# region = "eu-west-1"

# Production, be careful
[connections."prod/eu"]
kind = "aws"
profile = "prod"
protected = true

# My keys
[keybindings]
"app.quit" = [
  "q",  # muscle memory
]
"""


def _store(tmp_path: Path, text: str = COMMENTED) -> ConfigStore:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8", newline="")
    return ConfigStore(path=path)


def _text(store: ConfigStore) -> str:
    return store.path.read_bytes().decode("utf-8")


def test_changing_one_value_changes_only_that_line(tmp_path: Path) -> None:
    store = _store(tmp_path)
    entry = store.load().connections["sandbox"]

    store.update_connection(
        "sandbox",
        ConnectionEntry(name="sandbox", kind="aws", profile=entry.profile, protected=True),
    )

    assert _text(store) == COMMENTED.replace(
        "protected = false  # flip", "protected = true  # flip"
    )


def test_a_hash_inside_a_value_is_not_taken_for_a_comment(tmp_path: Path) -> None:
    store = _store(tmp_path)

    store.update_connection(
        "sandbox", ConnectionEntry(name="sandbox", kind="aws", profile="other#2")
    )

    assert _text(store) == COMMENTED.replace('"sandbox#1"', '"other#2"')


def test_a_setting_returned_to_its_default_keeps_only_a_commented_line(tmp_path: Path) -> None:
    unprotected = ConnectionEntry(name="prod/eu", kind="aws", profile="prod", protected=False)
    store = _store(tmp_path)
    store.update_connection("prod/eu", unprotected)
    assert _text(store) == COMMENTED.replace("protected = true\n", "")

    commented = COMMENTED.replace("protected = true\n", "protected = true  # ask first\n")
    store = _store(tmp_path, commented)
    store.update_connection("prod/eu", unprotected)
    assert _text(store) == commented.replace("= true  # ask", "= false  # ask")


def test_added_and_cleared_values_touch_only_their_own_lines(tmp_path: Path) -> None:
    store = _store(tmp_path)

    store.update_connection(
        "prod/eu", ConnectionEntry(name="prod/eu", kind="aws", region="eu-west-1", protected=True)
    )

    assert _text(store) == COMMENTED.replace(
        'profile = "prod"\nprotected = true\n', 'protected = true\nregion = "eu-west-1"\n'
    )


def test_removing_a_connection_takes_its_own_comments_and_no_others(tmp_path: Path) -> None:
    """A heading comment must never end up above a different connection."""
    store = _store(tmp_path)

    store.remove_connection("sandbox")

    assert (
        _text(store)
        == """\
# My settings

[defaults]

# Production, be careful
[connections."prod/eu"]
kind = "aws"
profile = "prod"
protected = true

# My keys
[keybindings]
"app.quit" = [
  "q",  # muscle memory
]
"""
    )


def test_removing_the_first_table_keeps_the_comment_that_opens_the_file(tmp_path: Path) -> None:
    store = _store(tmp_path, '# My settings\n[connections.a]\nkind = "aws"\n')

    store.remove_connection("a")

    assert _text(store) == "# My settings\n"


@pytest.mark.parametrize("gap", ["\n", "", "# note on b\n"], ids=["blank", "none", "comment"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_the_opening_comment_never_becomes_the_heading_of_the_next_connection(
    tmp_path: Path, gap: str, eol: str
) -> None:
    """``# Production`` ended up directly above the sandbox connection."""
    table_b = '[connections.b]\nkind = "aws"\n'
    text = f'# Production, be careful\n[connections.a]\nkind = "aws"\n{gap}{table_b}'
    store = _store(tmp_path, text.replace("\n", eol))

    store.remove_connection("a")

    kept = gap if gap.startswith("#") else ""
    expected = f"# Production, be careful\n\n{kept}{table_b}"
    assert store.path.read_bytes().decode() == expected.replace("\n", eol)


def test_adding_a_connection_appends_it(tmp_path: Path) -> None:
    store = _store(tmp_path)

    store.add_connection(ConnectionEntry(name="b.c", kind="aws", profile="b"))

    assert _text(store) == COMMENTED + '\n[connections."b.c"]\nkind = "aws"\nprofile = "b"\n'


def test_a_new_value_with_an_unusual_line_separator_keeps_the_comments(tmp_path: Path) -> None:
    """``splitlines`` also splits at U+2028, which TOML allows inside a value."""
    store = _store(tmp_path)
    entry = ConnectionEntry(name="new", kind="aws", profile="a\u2028b")

    store.add_connection(entry)

    assert _text(store).startswith(COMMENTED)
    assert store.load().connections["new"] == entry


def test_the_drafts_setting_is_added_and_removed_in_place(tmp_path: Path) -> None:
    store = _store(tmp_path)

    store.set_athena_sql_drafts(True)
    assert _text(store) == COMMENTED + "\n[athena]\nsql_drafts = true\n"
    store.set_athena_sql_drafts(False)
    assert _text(store) == COMMENTED + "\n[athena]\n"


def test_windows_line_endings_are_kept(tmp_path: Path) -> None:
    text = COMMENTED.replace("\n", "\r\n")
    store = _store(tmp_path, text)

    store.set_default_connection("prod/eu")
    store.add_connection(ConnectionEntry(name="b", kind="aws"))

    assert _text(store) == (
        text.replace('connection = "sandbox"', 'connection = "prod/eu"')
        + '\r\n[connections.b]\r\nkind = "aws"\r\n'
    )


def test_a_file_without_a_final_newline_is_extended_safely(tmp_path: Path) -> None:
    store = _store(tmp_path, '[connections.a]\nkind = "aws"')

    store.set_default_connection("a")

    assert _text(store) == '[connections.a]\nkind = "aws"\n\n[defaults]\nconnection = "a"\n'


@pytest.mark.parametrize(
    "text",
    [
        'connections = { a = { kind = "aws", profile = "p" } }\n',
        '[connections]\na.kind = "aws"\na.profile = "p"\n',
        '[connections]\na = { kind = "aws", profile = "p" }\n',
        '[connections.a]\nkind = "aws"\nprofile = """\np"""\n',
        '[connections.a]\nkind = "aws"\nprofile = """p\n[connections.b]\nkind = "aws"\n"""\n',
    ],
    ids=["inline-root", "dotted", "inline", "multi-line-value", "header-inside-a-value"],
)
def test_a_layout_that_cannot_be_edited_in_place_still_saves_the_right_values(
    tmp_path: Path, text: str
) -> None:
    store = _store(tmp_path, text)
    before = store.load()

    store.update_connection(
        "a", ConnectionEntry(name="a", kind="aws", profile="changed", protected=True)
    )
    store.add_connection(ConnectionEntry(name="b", kind="aws", profile="new"))
    store.remove_connection("a")

    after = store.load()
    assert "a" in before.connections
    assert after.connections == {"b": ConnectionEntry(name="b", kind="aws", profile="new")}


def test_an_edit_that_does_not_parse_back_to_the_request_is_never_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(
        config_store_module, "edit_toml", lambda text, *_args: text.replace("prod", "oops")
    )

    store.set_default_connection("prod/eu")

    loaded = store.load()
    assert loaded.defaults.connection == "prod/eu"
    assert loaded.connections["prod/eu"].protected is True


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_comments_survive_a_save_through_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles.toml"
    real.write_text(COMMENTED, encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(real)

    ConfigStore(path=link).set_default_connection("prod/eu")

    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == COMMENTED.replace(
        'connection = "sandbox"', 'connection = "prod/eu"'
    )
