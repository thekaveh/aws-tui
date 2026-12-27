"""Per-surface link rewriting.

``rewrite_for_surface`` walks every ``[text](target)`` link and:
  * strips forbidden (cross-surface / GitHub-source) links to bare text,
  * strips ``.ipynb`` links to bare text,
  * rewrites known published ``.md`` links to the surface's page route,
  * strips other relative ``.md`` links (non-manifest docs) to bare text,
  * leaves everything else (external URLs, ``#anchors``, images, ``../``) as-is.

A link inside a fenced code block or an inline code span is example text, so
the rewriter leaves it as written.
"""

from __future__ import annotations

import re
from pathlib import Path

from scripts.docs.links import is_forbidden
from scripts.docs.manifest import Manifest, Section

# Code is matched first and kept as written: a fenced block (``` or ~~~, also
# indented under a list item) up to a closing fence of the same character that
# is at least as long, or to the end of the page; or an inline code span (a run
# of backticks up to the next run of the same length, inside one paragraph).
# A backtick fence opener may not have a backtick in the rest of its line
# (CommonMark), so a line that starts with ```x``` is an inline span.
# Then [text](target) but NOT ![alt](target) images: negative lookbehind on '!'.
_LINK_RE = re.compile(
    r"(?P<code>^[ \t]*(?P<fence>(?P<fc>[`~])(?P=fc){2,})(?!(?<=`)[^\n]*`).*?"
    r"(?:\n[ \t]*(?P=fence)(?P=fc)*[ \t]*$|\Z)"
    r"|(?<!`)(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=ticks)(?!`))"
    r"|(?<!!)\[(?P<text>[^\]]*)\]\(\s*(?P<target>[^)\s]+)\s*\)",
    re.MULTILINE | re.DOTALL,
)


def wiki_slug(title: str) -> str:
    return title.replace(" ", "-")


def output_name(section: Section, surface: str) -> str:
    if section.id == "overview":
        return "index.md" if surface == "site" else "Home.md"
    if surface == "site":
        return f"{section.id}.md"
    return f"{wiki_slug(section.title)}.md"


def build_source_map(manifest: Manifest, surface: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for leaf in manifest.leaves():
        assert leaf.source is not None
        out[leaf.source] = output_name(leaf, surface)
    return out


def _split_anchor(target: str) -> tuple[str, str]:
    if "#" in target:
        path, _, anchor = target.partition("#")
        return path, f"#{anchor}"
    return target, ""


def rewrite_for_surface(md: str, surface: str, source_map: dict[str, str]) -> str:
    by_basename = {Path(canon).name: out for canon, out in source_map.items()}

    def repl(m: re.Match[str]) -> str:
        if m.group("code") is not None:
            return m.group(0)
        text, target = m.group("text"), m.group("target")
        # Python-Markdown accepts a leading issue number as an ATX heading.
        # Preserve the link label as prose when removing its destination.
        unlinked = "\\" + text if text.startswith("#") else text
        if is_forbidden(target, surface):
            return unlinked
        path, anchor = _split_anchor(target)
        if path.endswith(".ipynb"):
            return unlinked
        if path.endswith(".md") and not path.startswith(("/", "http")):
            mapped = by_basename.get(Path(path).name)
            if mapped is not None:
                # GitHub wiki routes omit the Markdown storage extension.
                # Linking to Architecture.md does not open Architecture.
                if surface == "wiki":
                    mapped = mapped.removesuffix(".md")
                return f"[{text}]({mapped}{anchor})"
            return unlinked  # relative .md to a non-published/internal doc
        return m.group(0)  # external, anchor-only, or otherwise untouched

    return _LINK_RE.sub(repl, md)
