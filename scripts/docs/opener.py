"""The project opening: one source, stamped into each entry page.

``docs/opener.yaml`` holds the opening once: a poster, a tagline, badge groups
and a summary of 100-150 words in two paragraphs (house style). ``render_opening``
turns it into the Markdown block that an entry page carries between the
``opening:start`` and ``opening:end`` markers. The README and the landing page
source (``docs/index.md``) are stamped from the file. The site landing page and
the wiki Home are generated from ``docs/index.md``, so they inherit the block.
"""

from __future__ import annotations

import html
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

OPENING_FILE = "docs/opener.yaml"
# The title is the display name, not a key of the source file (house style keeps
# the file to the opening's text and poster reference).
DISPLAY_NAME = "aws-tui"
ENTRY_PAGES = ("README.md", "docs/index.md")
START = "<!-- opening:start -->"
END = "<!-- opening:end -->"
SUMMARY_WORDS = (100, 150)
PARAGRAPH_MAX_WORDS = 75

_KEYS = frozenset({"tagline", "summary", "poster", "poster_alt", "badges"})
_GROUP_KEYS = frozenset({"group", "kind", "items"})
_BADGE_KEYS = frozenset({"alt", "src", "href"})
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_TAG_RE = re.compile(r"<[^>]+>")


class OpeningError(ValueError):
    """The opening source is invalid, or an entry page's opening cannot be stamped."""


@dataclass(frozen=True)
class Badge:
    alt: str
    src: str
    href: str | None


@dataclass(frozen=True)
class BadgeGroup:
    label: str
    status: bool
    badges: tuple[Badge, ...]


@dataclass(frozen=True)
class Opening:
    tagline: str
    summary: tuple[str, ...]
    poster: str
    poster_alt: str
    badge_groups: tuple[BadgeGroup, ...]


def word_count(text: str) -> int:
    """Count words as the house style does: tags, Markdown markup and images removed.

    A word is a run of non-space characters that holds a letter or a digit.
    Link text counts; link targets do not.
    """
    text = _IMAGE_RE.sub(" ", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _TAG_RE.sub(" ", text)
    return sum(1 for token in text.split() if any(ch.isalnum() for ch in token))


def _require(ok: bool, path: Path, message: str) -> None:
    if not ok:
        raise OpeningError(f"{path}: {message}")


def _check_summary(paragraphs: tuple[str, ...], path: Path) -> None:
    _require(len(paragraphs) == 2, path, "the summary must have exactly two paragraphs")
    counts = [word_count(paragraph) for paragraph in paragraphs]
    low, high = SUMMARY_WORDS
    _require(
        low <= sum(counts) <= high,
        path,
        f"the summary has {sum(counts)} words; it must have {low}-{high}",
    )
    _require(
        all(count <= PARAGRAPH_MAX_WORDS for count in counts),
        path,
        f"each summary paragraph must have at most {PARAGRAPH_MAX_WORDS} words",
    )


def _badge(raw: Any, path: Path) -> Badge:
    _require(isinstance(raw, dict) and set(raw) <= _BADGE_KEYS, path, "invalid badge entry")
    _require("alt" in raw and "src" in raw, path, "each badge needs alt and src")
    href = raw.get("href")
    return Badge(alt=str(raw["alt"]), src=str(raw["src"]), href=None if href is None else str(href))


def _group(raw: Any, path: Path) -> BadgeGroup:
    _require(isinstance(raw, dict) and set(raw) <= _GROUP_KEYS, path, "invalid badge group")
    _require("group" in raw and "items" in raw, path, "each badge group needs group and items")
    kind = raw.get("kind", "stack")
    _require(kind in ("stack", "status"), path, f"unknown badge kind {kind!r}")
    items = raw["items"]
    _require(isinstance(items, list) and items, path, "each badge group needs items")
    return BadgeGroup(
        label=str(raw["group"]),
        status=kind == "status",
        badges=tuple(_badge(item, path) for item in items),
    )


def load_opening(path: Path) -> Opening:
    """Read and validate ``docs/opener.yaml``. Raises ``OpeningError`` on any defect."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise OpeningError(f"{path}: cannot read the opening source: {exc}") from exc
    _require(isinstance(data, dict), path, "the source must be a mapping")
    _require(
        set(data) == _KEYS,
        path,
        f"the keys must be exactly {', '.join(sorted(_KEYS))}",
    )
    tagline = str(data["tagline"]).strip()
    _require(bool(tagline) and "\n" not in tagline, path, "the tagline must be one line")
    summary = str(data["summary"]).strip()
    paragraphs = tuple(part.strip() for part in re.split(r"\n\s*\n", summary))
    _check_summary(paragraphs, path)
    poster = str(data["poster"])
    _require(bool(poster) and not poster.startswith("/"), path, "poster must be a relative path")
    _require(isinstance(data["badges"], list), path, "badges must be a list of groups")
    groups = tuple(_group(raw, path) for raw in data["badges"])
    _require(bool(groups), path, "badges must list at least one group")
    seen_status = False
    for group in groups:
        _require(
            not (seen_status and not group.status),
            path,
            "status badge groups must come after every tech-stack group",
        )
        seen_status = seen_status or group.status
    return Opening(
        tagline=tagline,
        summary=paragraphs,
        poster=poster,
        poster_alt=str(data["poster_alt"]),
        badge_groups=groups,
    )


def _attr(value: str) -> str:
    return html.escape(value, quote=True)


def _text(value: str) -> str:
    return html.escape(value, quote=False)


def _badge_html(badge: Badge) -> str:
    img = f'<img alt="{_attr(badge.alt)}" src="{_attr(badge.src)}">'
    return f'<a href="{_attr(badge.href)}">{img}</a>' if badge.href else img


def render_opening(opening: Opening, poster_path: str) -> str:
    """Return the opening block, markers included, for a page whose poster is ``poster_path``."""
    blocks = [START]
    blocks.append(
        '<p align="center">\n'
        f'  <img src="{_attr(poster_path)}" alt="{_attr(opening.poster_alt)}" width="100%">\n'
        "</p>"
    )
    blocks.append(f'<h1 align="center">{DISPLAY_NAME}</h1>')
    blocks.append(f'<p align="center"><strong>{_text(opening.tagline)}</strong></p>')
    for group in opening.badge_groups:
        rows = [f"  <strong>{_text(group.label)}:</strong><br>"]
        rows += [f"  {_badge_html(badge)}" for badge in group.badges]
        blocks.append('<p align="center">\n' + "\n".join(rows) + "\n</p>")
    blocks.extend(opening.summary)
    blocks.append(END)
    return "\n\n".join(blocks)


def stamp(page: str, block: str) -> str:
    """Replace the text from ``START`` through ``END`` in ``page`` with ``block``."""
    _require_markers(page)
    start = page.index(START)
    end = page.index(END) + len(END)
    return page[:start] + block + page[end:]


def _require_markers(page: str) -> None:
    if page.count(START) != 1 or page.count(END) != 1 or page.index(END) < page.index(START):
        raise OpeningError("the page needs one opening:start marker before one opening:end marker")


def _page_block(repo_root: Path, rel: str, opening: Opening) -> tuple[Path, str]:
    """Return the page path and its expected full text, with the poster path relative to the page."""
    page_path = repo_root / rel
    poster = posixpath.relpath(opening.poster, posixpath.dirname(rel) or ".")
    current = page_path.read_text(encoding="utf-8")
    return page_path, stamp(current, render_opening(opening, poster))


def stamp_entry_pages(repo_root: str | Path) -> None:
    """Write the opening into every entry page. Used by ``build_docs --opening``."""
    repo_root = Path(repo_root)
    opening = load_opening(repo_root / OPENING_FILE)
    for rel in ENTRY_PAGES:
        page_path, text = _page_block(repo_root, rel, opening)
        page_path.write_text(text, encoding="utf-8")


def opening_drift(repo_root: str | Path) -> list[str]:
    """Return one message per defect: an invalid source, a missing poster or a stale page."""
    repo_root = Path(repo_root)
    try:
        opening = load_opening(repo_root / OPENING_FILE)
    except OpeningError as exc:
        return [str(exc)]
    messages: list[str] = []
    if not (repo_root / opening.poster).is_file():
        messages.append(f"{opening.poster}: the poster named by {OPENING_FILE} is missing")
    for rel in ENTRY_PAGES:
        try:
            page_path, expected = _page_block(repo_root, rel, opening)
        except (OpeningError, OSError) as exc:
            messages.append(f"{rel}: cannot check the opening: {exc}")
            continue
        if page_path.read_text(encoding="utf-8") != expected:
            messages.append(
                f"{rel}: the opening differs from {OPENING_FILE}; run make docs-opening"
            )
    return messages
