"""Dialog colours follow the active aws-tui theme.

Widget ``DEFAULT_CSS`` can name only Textual's own palette. ``$surface`` and
``$secondary`` come from Textual's theme, which the aws-tui themes do not set,
so a dialog that used them showed Textual's dark grey in every theme, the
light ones too. The shared overlay ``operational-panes.tcss`` is appended to
each built-in theme and overrides those rules with the theme's variables.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import re
from pathlib import Path

import pytest
from textual.app import App
from textual.css.stylesheet import Stylesheet

import aws_tui.ui.widgets as widgets_package
from aws_tui.infra.theme_store import ThemeStore

_TEXTUAL_ONLY = ("$surface", "$secondary")
_OVERLAY = Path(widgets_package.__file__).parents[1] / "themes" / "operational-panes.tcss"
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _rules(css: str) -> list[tuple[list[str], dict[str, str]]]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules = []
    for selectors, body in _RULE.findall(css):
        declarations = {}
        for declaration in body.split(";"):
            name, _, value = declaration.partition(":")
            if value.strip():
                declarations[name.strip()] = value.strip()
        rules.append(([" ".join(s.split()) for s in selectors.split(",")], declarations))
    return rules


def _widget_rules() -> list[tuple[str, str, str, str]]:
    """``(module, selector, property, value)`` for each Textual-only palette use."""
    found = []
    for module_info in pkgutil.walk_packages(widgets_package.__path__, "aws_tui.ui.widgets."):
        module = importlib.import_module(module_info.name)
        for _name, cls in inspect.getmembers(module, inspect.isclass):
            css = cls.__dict__.get("DEFAULT_CSS")
            if cls.__module__ != module.__name__ or not isinstance(css, str):
                continue
            for selectors, declarations in _rules(css):
                for prop, value in declarations.items():
                    if any(token in value for token in _TEXTUAL_ONLY):
                        found.extend((module.__name__, s, prop, value) for s in selectors)
    return found


def test_the_scan_finds_the_dialog_rules_it_guards() -> None:
    selectors = {selector for _module, selector, _prop, _value in _widget_rules()}
    assert "S3ObjectDetailsModal > Vertical" in selectors
    assert "GlueComparisonModal Input" in selectors
    assert len(selectors) >= 12


def test_every_textual_palette_rule_is_overridden_with_theme_variables() -> None:
    overlay: dict[str, dict[str, str]] = {}
    for selectors, declarations in _rules(_OVERLAY.read_text(encoding="utf-8")):
        for selector in selectors:
            overlay.setdefault(selector, {}).update(declarations)
    missing = []
    for module, selector, prop, _value in _widget_rules():
        override = overlay.get(selector, {}).get(prop)
        if override is None or any(token in override for token in _TEXTUAL_ONLY):
            missing.append(f"{module}: {selector} {{ {prop} }}")
    assert not missing, "rules without a theme override:\n" + "\n".join(missing)


@pytest.mark.parametrize("theme", ThemeStore.BUILTIN_NAMES)
def test_dialog_frames_resolve_to_the_theme_surface(theme: str) -> None:
    """The overlay parses with every theme and the frame takes its ``$bg-elev``."""
    css = ThemeStore().load_builtin(theme)
    elevated = re.search(r"^\$bg-elev:\s*(#[0-9a-fA-F]{6});", css, flags=re.MULTILINE)
    assert elevated is not None
    stylesheet = Stylesheet(variables=App().get_css_variables())
    stylesheet.add_source(css, read_from=("test", f"{theme}.tcss"))
    stylesheet.parse()
    backgrounds = [
        str(rule.styles.background.hex).lower()
        for rule in stylesheet.rules
        if any(
            "S3ObjectDetailsModal" in selector.css and selector.css.endswith("Vertical")
            for selector in rule.selector_set
        )
        and rule.styles.has_rule("background")
    ]
    assert elevated.group(1).lower() in backgrounds, backgrounds
