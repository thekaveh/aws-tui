import re
import textwrap
from pathlib import Path

import pytest
import scripts.docs.render_diagrams as render_diagrams
from scripts.docs.build_docs import (
    DocsCheckError,
    _assert_dirs_equal,
    _copy_referenced_assets,
    _referenced_assets,
    _rewrite_images,
    build,
    render_mkdocs_yml,
    render_package_readme,
    render_site,
    render_wiki,
)
from scripts.docs.manifest import ManifestError, load_manifest, parse_manifest
from scripts.docs.render_diagrams import render_all

REPO_ROOT = Path(__file__).resolve().parents[2]


def _fixture(tmp_path: Path):
    docs = tmp_path / "docs"
    (docs / "stylesheets").mkdir(parents=True)
    font_dir = tmp_path / "assets" / "fonts" / "fira-code"
    font_dir.mkdir(parents=True)
    (font_dir / "FiraCode-Regular.ttf").write_bytes(b"test-regular-font")
    (font_dir / "FiraCode-Bold.ttf").write_bytes(b"test-bold-font")
    (docs / "index.md").write_text("# aws-tui\n\nWelcome.\n")
    (docs / "architecture.md").write_text(
        "# Architecture\n\n![arch](diagrams/img/architecture.png)\n\n"
        "See [keys](keybindings.md) and [repo](https://github.com/thekaveh/aws-tui/blob/main/x).\n"
    )
    (docs / "keybindings.md").write_text("# Keybindings\n\nKeys.\n")
    (docs / "stylesheets" / "extra.css").write_text("/* theme */\n")
    (docs / "diagrams" / "img").mkdir(parents=True)
    (docs / "diagrams" / "img" / "architecture.png").write_bytes(b"\x89PNG\r\n\x1a\nX")
    (docs / "diagrams" / "architecture.html").write_text(
        "<html><svg xmlns='http://www.w3.org/2000/svg' "
        "viewBox='0 0 16 9'><text>Architecture &middot; layers</text></svg></html>"
    )
    m = parse_manifest(
        textwrap.dedent(
            """
            surfaces: [repo, site, wiki]
            numbering: per-doc
            sections:
              - { id: overview, title: Overview, source: docs/index.md }
              - id: dev
                title: Development
                children:
                  - { id: architecture, title: Architecture, source: docs/architecture.md, diagrams: [architecture] }
                  - { id: keybindings, title: Keybindings, source: docs/keybindings.md }
            diagrams:
              - { id: architecture, master: docs/diagrams/architecture.html }
            """
        )
    )
    return m, tmp_path


def test_render_site_emits_pages_assets_and_rewrites(tmp_path):
    m, root = _fixture(tmp_path)
    out = root / "generated" / "site"
    render_site(m, root, out)
    assert (out / "index.md").is_file()
    assert (out / "architecture.md").is_file()
    assert (out / "stylesheets" / "extra.css").is_file()
    assert not (out / "javascripts").exists()
    body = (out / "architecture.md").read_text()
    assert "assets/img/architecture.svg" in body  # image rewritten to SVG
    assert "[keys](keybindings.md)" in body  # internal .md kept
    assert "https://github.com/thekaveh/aws-tui/blob" not in body  # forbidden stripped


def test_render_wiki_emits_special_pages_and_images(tmp_path):
    m, root = _fixture(tmp_path)
    out = root / "generated" / "wiki"
    render_wiki(m, root, out)
    assert (out / "Home.md").is_file()
    assert (out / "Architecture.md").is_file()
    assert (out / "Keybindings.md").is_file()
    assert (out / "_Sidebar.md").is_file()
    assert (out / "_Footer.md").is_file()
    assert (out / "img" / "architecture.png").is_file()
    body = (out / "Architecture.md").read_text()
    assert "img/architecture.png" in body
    assert "[keys](Keybindings)" in body
    assert "[keys](Keybindings.md)" not in body
    sidebar = (out / "_Sidebar.md").read_text()
    assert "[1. Overview](Home)" in sidebar
    assert "2. Development" in sidebar
    assert "[2.1. Architecture](Architecture)" in sidebar


def test_wiki_sidebar_keeps_each_group_label_out_of_the_previous_item(tmp_path):
    """GitHub renders the sidebar as CommonMark.

    A bare bold line right after a list item is a lazy continuation of that item,
    so the group label and its whole indented child list used to render inside
    the previous entry ("1. Overview").
    """
    from markdown_it import MarkdownIt

    m, root = _fixture(tmp_path)
    out = root / "generated" / "wiki"
    render_wiki(m, root, out)
    html = MarkdownIt("commonmark").render((out / "_Sidebar.md").read_text())
    overview_item = html.split("<li>", 2)[1]
    assert "2. Development" not in overview_item
    assert "<li><strong>2. Development</strong>" in html


def test_three_surface_build_keeps_svg_assets_byte_identical(tmp_path, monkeypatch):
    m, root = _fixture(tmp_path)
    canonical_dir = root / "docs" / "diagrams" / "img"
    site_dir = root / "generated" / "site"
    wiki_dir = root / "generated" / "wiki"

    def write_test_png(_svg, out_path, *, width=1600):
        del width
        Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nTEST")

    # The fixture fonts are placeholders, so skip the raster-only text outlining too.
    monkeypatch.setattr(render_diagrams, "outline_text", lambda svg, **_: svg)
    monkeypatch.setattr(render_diagrams, "svg_to_png", write_test_png)
    render_all(m, root, site_dir / "assets" / "img", canonical_dir)
    render_site(m, root, site_dir)
    render_wiki(m, root, wiki_dir)

    # One canonical asset, byte-identical on every surface that embeds it --
    # but each surface embeds a different format. The site references the SVG;
    # the generated wiki markdown references the PNG and never an SVG, so
    # copying SVGs there too put ~5 MB of unreferenced bytes into the wiki's
    # own git history on every sync. Assert the bytes each surface actually
    # uses, and that the dead copy stays gone.
    canonical_svg = (canonical_dir / "architecture.svg").read_bytes()
    site_svg = (site_dir / "assets" / "img" / "architecture.svg").read_bytes()
    assert canonical_svg == site_svg

    canonical_png = (canonical_dir / "architecture.png").read_bytes()
    wiki_png = (wiki_dir / "img" / "architecture.png").read_bytes()
    assert canonical_png == wiki_png

    assert not (wiki_dir / "img" / "architecture.svg").exists()


def test_render_mkdocs_yml_has_nav_and_no_repo_url(tmp_path):
    m, _ = _fixture(tmp_path)
    text = render_mkdocs_yml(m)
    assert "repo_url" not in text
    assert "edit_uri" not in text
    assert "docs_dir: generated/site" in text
    assert "1. Overview: index.md" in text
    assert "2. Development:" in text
    assert "2.1. Architecture: architecture.md" in text
    assert "arithmatex" not in text
    assert "MathJax" not in text
    assert "mathjax" not in text
    assert "cdn.jsdelivr.net" not in text


def test_render_mkdocs_yml_makes_strict_builds_fail_on_bad_links(tmp_path):
    """A broken anchor or an unrecognized relative link was only an INFO line."""
    import yaml

    m, _ = _fixture(tmp_path)
    config = yaml.safe_load(render_mkdocs_yml(m))
    assert config["validation"] == {
        "nav": {"omitted_files": "warn"},
        "links": {"anchors": "warn", "unrecognized_links": "warn"},
    }


def test_build_check_is_deterministic(tmp_path):
    _m, root = _fixture(tmp_path)
    (root / "docs" / "manifest.yaml").write_text(_manifest_yaml())
    # build --check must not raise (idempotent regeneration).
    build(root / "docs" / "manifest.yaml", root, site=True, wiki=True, check=True)


def _manifest_yaml() -> str:
    return textwrap.dedent(
        """
        surfaces: [repo, site, wiki]
        numbering: per-doc
        sections:
          - { id: overview, title: Overview, source: docs/index.md }
          - id: dev
            title: Development
            children:
              - { id: architecture, title: Architecture, source: docs/architecture.md, diagrams: [architecture] }
              - { id: keybindings, title: Keybindings, source: docs/keybindings.md }
        diagrams:
          - { id: architecture, master: docs/diagrams/architecture.html }
        """
    )


def test_assert_dirs_equal_detects_difference(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "f.txt").write_text("one")
    (b / "f.txt").write_text("two")
    # ``DocsCheckError``, not ``AssertionError``: these are CI gates, and
    # ``python -O`` strips ``assert`` -- which would let the determinism check
    # pass silently while publishing drifted output.
    with pytest.raises(DocsCheckError):
        _assert_dirs_equal(a, b)


def test_package_surface_is_generated_and_checked(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text("# Overview\n", encoding="utf-8")
    (docs / "package.md").write_text("# Package\n\nCanonical.\n", encoding="utf-8")
    manifest_path = docs / "manifest.yaml"
    manifest_path.write_text(
        textwrap.dedent(
            """
            surfaces: [repo, package]
            numbering: per-doc
            package: { source: docs/package.md, output: PYPI.md }
            sections:
              - { id: overview, title: Overview, source: docs/index.md }
            diagrams: []
            """
        ),
        encoding="utf-8",
    )

    build(manifest_path, tmp_path, package=True)
    manifest = parse_manifest(manifest_path.read_text(encoding="utf-8"))

    assert (tmp_path / "PYPI.md").read_text(encoding="utf-8") == render_package_readme(
        manifest, tmp_path
    )
    build(manifest_path, tmp_path, check=True)
    (tmp_path / "PYPI.md").write_text("stale\n", encoding="utf-8")
    with pytest.raises(DocsCheckError, match="package README is stale"):
        build(manifest_path, tmp_path, check=True)


def test_rewrite_images_rewrites_every_asset_not_just_the_screenshot():
    """A single hard-coded filename left the poster unrewritten on both surfaces."""
    md = (
        '<img src="../assets/aws-tui-poster.png" width="100%">\n'
        '<img src="../assets/screenshots/aws-tui-running.png" width="100%">\n'
    )

    site = _rewrite_images(md, "site")
    wiki = _rewrite_images(md, "wiki")

    assert 'src="assets/img/aws-tui-poster.png"' in site
    assert 'src="assets/img/aws-tui-running.png"' in site
    assert 'src="img/aws-tui-poster.png"' in wiki
    assert 'src="img/aws-tui-running.png"' in wiki
    assert "../assets/" not in site + wiki


def test_referenced_assets_reports_nested_and_top_level_embeds():
    md = (
        '<img src="../assets/aws-tui-poster.png">\n'
        '<img src="../assets/screenshots/aws-tui-running.png">\n'
    )

    assert _referenced_assets(md) == {
        "aws-tui-poster.png",
        "screenshots/aws-tui-running.png",
    }


def test_copy_referenced_assets_fails_when_an_embedded_asset_is_missing(tmp_path):
    with pytest.raises(ManifestError, match="does not exist"):
        _copy_referenced_assets(tmp_path, {"absent.png"}, tmp_path / "out")


def test_copy_referenced_assets_rejects_a_basename_collision(tmp_path):
    for rel in ("a/logo.png", "b/logo.png"):
        target = tmp_path / "assets" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")

    with pytest.raises(ManifestError, match="share the basename"):
        _copy_referenced_assets(tmp_path, {"a/logo.png", "b/logo.png"}, tmp_path / "out")


_ORDERED_ITEM = re.compile(r"^\d+\.\s")
_SHALLOW_ITEM = re.compile(r"^ {1,3}(?:[-*+]|\d+\.)\s")
_FENCE = re.compile(r"^\s*(?:```|~~~)")


def _shallow_items_under_numbered_items(text: str) -> list[int]:
    """Line numbers of list items indented 1-3 spaces under a numbered item.

    GitHub (CommonMark) nests such an item, but Python-Markdown on the Pages site
    needs four spaces and renders it as one more numbered step.
    """
    found: list[int] = []
    in_fence = False
    in_ordered = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence or not line.strip():
            continue
        if _ORDERED_ITEM.match(line):
            in_ordered = True
        elif not line[0].isspace():
            in_ordered = False
        elif in_ordered and _SHALLOW_ITEM.match(line):
            found.append(number)
    return found


def test_shallow_item_check_flags_a_three_space_bullet_under_a_numbered_step():
    old = "1. Log in.\n2. Fill in:\n   - Owner: `thekaveh`\n   - Repository name\n3. Save.\n"
    fixed = old.replace("   - ", "    - ")

    assert _shallow_items_under_numbered_items(old) == [3, 4]
    assert _shallow_items_under_numbered_items(fixed) == []


@pytest.mark.parametrize(
    "source",
    [
        leaf.source
        for leaf in load_manifest(REPO_ROOT / "docs" / "manifest.yaml", REPO_ROOT).leaves()
        if leaf.source
    ],
)
def test_published_pages_indent_items_under_numbered_steps_by_four_spaces(source):
    """A three-space bullet in RELEASING 4.1 showed seven steps on the site instead of three."""
    text = (REPO_ROOT / source).read_text(encoding="utf-8")

    assert _shallow_items_under_numbered_items(text) == []
