import os
import re
import stat
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image
from scripts.docs.manifest import load_manifest, parse_manifest
from scripts.docs.render_diagrams import (
    _same_committed_png,
    check_committed_assets,
    copy_assets,
    extract_svg,
    outline_text,
    render_all,
    render_svg,
    svg_to_png,
)

_SVG_NS = "http://www.w3.org/2000/svg"
REPO_ROOT = Path(__file__).resolve().parents[2]
# Relative to a repository root, so a test can rebuild the layout under tmp_path.
_FONT_DIR = Path("assets") / "fonts" / "fira-code"
_REGULAR_FONT = _FONT_DIR / "FiraCode-Regular.ttf"
_BOLD_FONT = _FONT_DIR / "FiraCode-Bold.ttf"
# The vendored fonts themselves, independent of the working directory.
_REPO_REGULAR_FONT = REPO_ROOT / _REGULAR_FONT
_REPO_BOLD_FONT = REPO_ROOT / _BOLD_FONT


def _png_bytes(image: Image.Image) -> bytes:
    from io import BytesIO

    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _write_test_font(repo_root: Path) -> None:
    font_dir = repo_root / "assets" / "fonts" / "fira-code"
    font_dir.mkdir(parents=True)
    (font_dir / "FiraCode-Regular.ttf").write_bytes(b"test-regular-font")
    (font_dir / "FiraCode-Bold.ttf").write_bytes(b"test-bold-font")


def _require_cairosvg():
    try:
        import cairosvg  # noqa: F401
    except (ImportError, OSError) as exc:
        pytest.skip(f"cairosvg/libcairo unavailable: {exc}")


def test_extract_svg_pulls_inline_svg():
    html = "<html><body><svg width='10'><rect/></svg></body></html>"
    assert extract_svg(html) == "<svg width='10'><rect/></svg>"


def test_extract_svg_sanitizes_named_entities():
    html = "<svg><text>A &middot; B &Sigma; C &amp; D &#160; E</text></svg>"
    out = extract_svg(html)
    assert "&middot;" not in out
    assert "&Sigma;" not in out
    assert "·" in out
    assert "Σ" in out
    assert "&amp;" in out  # standard XML entity preserved
    assert "&#160;" in out  # numeric entity preserved


def test_extract_svg_escapes_xml_significant_html_aliases():
    html = (
        "<svg><text data-amp='&AMP;' data-lt='&LT;' data-quote='&QUOT;'>"
        "&AMP;&LT;&QUOT;</text></svg>"
    )

    out = extract_svg(html)
    root = ET.fromstring(out)
    text = root.find("text")

    assert "&amp;" in out
    assert "&lt;" in out
    assert "&quot;" in out
    assert text is not None
    assert text.attrib == {"data-amp": "&", "data-lt": "<", "data-quote": '"'}
    assert text.text == '&<"'


def test_extract_svg_rejects_unknown_named_entities():
    with pytest.raises(ValueError, match=r"unknown named HTML entity.*&notARealEntity;"):
        extract_svg("<svg><text>&notARealEntity;</text></svg>")


def test_extract_svg_raises_when_absent():
    with pytest.raises(ValueError, match="no <svg>"):
        extract_svg("<html>nope</html>")


def test_svg_to_png_writes_png_magic(tmp_path):
    _require_cairosvg()
    svg = "<svg xmlns='http://www.w3.org/2000/svg' width='4' height='4'><rect width='4' height='4' fill='red'/></svg>"
    out = tmp_path / "x.png"
    svg_to_png(svg, out, width=4)
    assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_svg_to_png_default_keeps_landscape_exports_at_two_times_source_size(tmp_path):
    _require_cairosvg()
    svg = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1600 900'/>"
    out = tmp_path / "landscape.png"

    svg_to_png(svg, out)

    with Image.open(out) as image:
        assert image.size == (3200, 1800)


def test_committed_png_comparison_allows_bounded_cross_platform_raster_drift():
    baseline = Image.new("RGBA", (100, 100), "black")
    platform_render = baseline.copy()
    for x in range(20):
        for y in range(20):
            platform_render.putpixel((x, y), (102, 102, 102, 255))

    assert _same_committed_png(_png_bytes(baseline), _png_bytes(platform_render))

    visually_stale = baseline.copy()
    for x in range(25):
        for y in range(25):
            visually_stale.putpixel((x, y), (102, 102, 102, 255))

    assert not _same_committed_png(_png_bytes(baseline), _png_bytes(visually_stale))


def test_render_all_writes_svg_and_png(tmp_path):
    _require_cairosvg()
    _write_test_font(tmp_path)
    (tmp_path / "docs" / "diagrams").mkdir(parents=True)
    (tmp_path / "docs" / "diagrams" / "d.html").write_text(
        "<svg xmlns='http://www.w3.org/2000/svg' width='4' height='4'><rect width='4' height='4'/></svg>"
    )
    m = parse_manifest(
        textwrap.dedent(
            """
            surfaces: [site]
            numbering: per-doc
            sections: [{id: overview, title: O, source: docs/diagrams/d.html, diagrams: [system]}]
            diagrams: [{id: system, master: docs/diagrams/d.html}]
            """
        )
    )
    site_img = tmp_path / "generated" / "site" / "assets" / "img"
    png_dir = tmp_path / "docs" / "diagrams" / "img"
    render_all(m, tmp_path, site_img, png_dir)
    assert (site_img / "system.svg").is_file()
    assert (png_dir / "system.svg").is_file()
    assert (png_dir / "system.svg").read_text(encoding="utf-8").startswith("<svg")
    assert (png_dir / "system.svg").read_text(encoding="utf-8").endswith("\n")
    assert (site_img / "system.svg").read_text(encoding="utf-8").endswith("\n")
    assert (png_dir / "system.png").read_bytes()[:4] == b"\x89PNG"
    for asset in (png_dir / "system.svg", png_dir / "system.png"):
        if os.name == "nt":
            assert not asset.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            assert os.access(asset, os.W_OK)
        else:
            assert stat.S_IMODE(asset.stat().st_mode) == 0o644


def test_check_committed_assets_detects_stale_and_unexpected_assets(tmp_path):
    _require_cairosvg()
    _write_test_font(tmp_path)
    diagrams = tmp_path / "docs" / "diagrams"
    diagrams.mkdir(parents=True)
    (diagrams / "d.html").write_text(
        "<svg xmlns='http://www.w3.org/2000/svg' width='4' height='4'>"
        "<rect width='4' height='4'/></svg>"
    )
    manifest = parse_manifest(
        textwrap.dedent(
            """
            surfaces: [site]
            numbering: per-doc
            sections: [{id: overview, title: O, source: docs/diagrams/d.html, diagrams: [system]}]
            diagrams: [{id: system, master: docs/diagrams/d.html}]
            """
        )
    )
    committed = diagrams / "img"
    render_all(manifest, tmp_path, tmp_path / "generated", committed)

    assert check_committed_assets(manifest, tmp_path) == []

    (committed / "system.svg").write_text("<svg/>", encoding="utf-8")
    Image.new("RGBA", (4, 4), "red").save(committed / "system.png")
    (committed / "orphan.png").write_bytes(b"orphan")
    assert check_committed_assets(manifest, tmp_path) == [
        "orphan.png",
        "system.png",
        "system.svg",
    ]


def test_copy_assets_copies_pngs_and_leaves_svgs_behind(tmp_path):
    """The wiki embeds PNGs only; copying SVGs too was ~5 MB of dead weight.

    The wiki is a separate git repository, so anything synced into it stays in
    that repository's history permanently.
    """
    src = tmp_path / "docs" / "diagrams" / "img"
    src.mkdir(parents=True)
    (src / "system.png").write_bytes(b"\x89PNG\r\n\x1a\nDATA")
    (src / "system.svg").write_text("<svg/>", encoding="utf-8")
    wiki_img = tmp_path / "generated" / "wiki" / "img"
    copy_assets(tmp_path, wiki_img)
    assert (wiki_img / "system.png").read_bytes().startswith(b"\x89PNG")
    assert not (wiki_img / "system.svg").exists()


def test_render_svg_embeds_regular_and_bold_fonts_without_external_dependency(tmp_path):
    _write_test_font(tmp_path)
    master = tmp_path / "docs" / "diagrams" / "d.html"
    master.parent.mkdir(parents=True)
    master.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><text>Diagram</text></svg>',
        encoding="utf-8",
    )

    svg = render_svg(master, font_path=tmp_path / "assets/fonts/fira-code/FiraCode-Regular.ttf")

    assert svg.count('@font-face { font-family: "Fira Code Embedded";') == 2
    assert "data:font/ttf;base64,dGVzdC1yZWd1bGFyLWZvbnQ=" in svg
    assert "data:font/ttf;base64,dGVzdC1ib2xkLWZvbnQ=" in svg
    assert "font-style: normal; font-weight: 400;" in svg
    assert "font-style: normal; font-weight: 600 700;" in svg
    assert "fonts.googleapis.com" not in svg
    assert "fonts.gstatic.com" not in svg
    assert "@import" not in svg
    assert "url(http" not in svg


def test_diagram_masters_load_both_vendored_fonts_without_external_urls() -> None:
    repo_root = Path(__file__).parents[2]
    for master in (repo_root / "docs" / "diagrams").glob("*.html"):
        text = master.read_text(encoding="utf-8")
        assert text.count('@font-face { font-family: "Fira Code Embedded";') == 2, master
        assert 'url("../../assets/fonts/fira-code/FiraCode-Regular.ttf")' in text, master
        assert 'url("../../assets/fonts/fira-code/FiraCode-Bold.ttf")' in text, master
        assert "font-style: normal; font-weight: 400;" in text, master
        assert "font-style: normal; font-weight: 600 700;" in text, master
        assert "fonts.googleapis.com" not in text, master
        assert "fonts.gstatic.com" not in text, master
        assert "@import" not in text, master
        assert "url(http" not in text, master
        assert "JetBrains Mono" not in text, master


def test_architecture_diagram_is_landscape_and_current():
    repo_root = Path(__file__).parents[2]
    master = (repo_root / "docs/diagrams/architecture.html").read_text(encoding="utf-8")
    svg = extract_svg(master)
    root = ET.fromstring(svg)
    view_box = tuple(float(value) for value in root.attrib["viewBox"].split())
    title = root.find("{http://www.w3.org/2000/svg}title")
    description = root.find("{http://www.w3.org/2000/svg}desc")

    assert view_box[2] > view_box[3]
    assert title is not None
    assert "EMR Serverless" in (title.text or "")
    assert description is not None
    assert "EMR Serverless" in (description.text or "")
    for label in (
        "TEXTUAL VIEW",
        "VIEWMODEL / VMX",
        "SERVICE",
        "DOMAIN",
        "INFRA",
        "S3",
        "EMR Serverless",
        "AWS Glue",
        "Amazon Athena",
        "runtime AWS + filesystem I/O",
        "AwsSession client contexts for Glue and Athena",
        "S3 and EMR services build service-owned aioboto3 sessions",
        "credentials, config, OS-backed stores",
        "await hosted VM shutdown",
        "then dispose outgoing VM",
        "exact connection + region",
        "GluePage",
        "AthenaPage",
        "GluePageVM",
        "GlueCatalogVM",
        "GlueJobsVM",
        "GlueCrawlersVM",
        "AthenaPageVM",
        "AthenaQueryVM",
        "AthenaHistoryVM",
        "AthenaResultsVM",
        "AthenaSavedVM",
        "ServiceSelectionStore",
        "ConnectionResolver",
        "QueryContext",
        "TableRef",
        "IcebergInspector",
        "AthenaQueryRunner",
        "OpenAthenaTableRequest",
        "OpenGlueTableRequest",
        "OpenS3LocationRequest",
        "Lake Formation",
        "ContextPicker",
        "ServiceTabStrip",
        "TableClipboardVM",
        "CopyTableReferenceRequest",
        "copy quoted table ref",
        "same-source insert",
    ):
        assert label in svg
    for inaccurate_claim in (
        "only layer touching external systems",
        "Infrastructure owns external I/O",
        "sessions + SDK client construction",
        "AwsSessionFactory",
    ):
        assert inaccurate_claim not in master
    assert "Glue-to-Athena" in svg
    assert "Snapshot time travel" in svg
    assert 'data-route="orthogonal"' in svg

    groups = {
        group.attrib["id"]: " ".join(group.itertext())
        for group in root.iter()
        if group.tag.endswith("g") and "id" in group.attrib
    }
    assert "DualPane" in groups["textual-views"]
    assert "service_view_factory.py" in groups["textual-views"]
    assert "S3Page" not in groups["textual-views"]
    assert "ContextPicker" in groups["textual-views"]
    assert "ServiceTabStrip" in groups["textual-views"]
    assert "ServiceSelectionStore" in groups["viewmodels"]
    assert "TableClipboardVM" in groups["viewmodels"]
    assert "ServiceSelectionStore" not in groups["infrastructure"]
    assert "CopyTableReferenceRequest" in groups["cross-service-handoffs"]
    assert "S3FS + LocalFS" in groups["domain-models"]
    assert "CrossFsCopy / Move" in groups["domain-models"]
    assert "TransferJournal" in groups["domain-models"]
    assert "EMR Serverless Client" in groups["domain-models"]
    assert "S3 log adapter" in groups["domain-models"]
    # The domain -> infrastructure arrows run straight, like every other band.
    #
    # They used to detour around the infrastructure caption, which sat centred
    # at x=625 directly in their path. That removed the crossing but introduced
    # a worse artifact: the two detours together traced a closed rectangle
    # (x 330..920, y 635..672) around the caption, reading as an unlabeled box.
    # The caption is now two shorter lines centred at x=585, inside the
    # arrow-free gap between the x=455 and x=715 columns, so the arrows can run
    # straight without crossing anything. Assert the property, not the path
    # strings: every arrow in this band is vertical, and the caption sits
    # strictly between two adjacent arrows.
    band_arrows = sorted(int(x) for x in re.findall(r'd="M(\d+) 610V680"', svg))
    assert band_arrows == [195, 455, 715, 975]
    assert "V635H" not in svg, "the detour routing is back"
    caption_group = re.search(r'<g fill="#fdba74"[^>]*>(.*?)</g>', svg, re.S)
    assert caption_group is not None, "infrastructure caption group not found"
    caption_x = [int(m) for m in re.findall(r'<text x="(\d+)"', caption_group.group(1))]
    assert caption_x, "infrastructure caption not found"
    for x in caption_x:
        assert 455 < x < 715, f"caption at x={x} sits in an arrow's path"


def test_operations_flow_assigns_transfer_journal_to_dual_pane() -> None:
    master = (REPO_ROOT / "docs/diagrams/operations-flow.html").read_text(encoding="utf-8")

    assert 'data-owner="DualPaneVM" data-target="TransferJournal"' in master
    assert 'd="M180 215V270H1230V215"' in master
    assert 'd="M620 165H1080"' not in master


@pytest.mark.parametrize("diagram", ["architecture", "operations-flow"])
def test_provider_routes_are_visible_and_explain_optional_peek(diagram: str) -> None:
    """A hidden SVG description alone cannot repair the incomplete figures."""
    master = (REPO_ROOT / f"docs/diagrams/{diagram}.html").read_text(encoding="utf-8")
    root = ET.fromstring(extract_svg(master))
    namespace = "{http://www.w3.org/2000/svg}"
    visible = " ".join(" ".join(node.itertext()) for node in root.iter(f"{namespace}text"))
    assert "CloudWatch" in visible
    assert "DuckDB" in visible or "NativeDuckDb" in visible
    assert "optional" in visible.lower()
    assert "S3" in visible
    description = root.find(f"{namespace}desc")
    assert description is not None
    explanation = " ".join(description.itertext())
    for contract in ("CloudWatch", "follow", "direct S3", "extensions", "Athena"):
        assert contract in explanation


def _outline(body: str) -> ET.Element:
    svg = f"<svg xmlns='{_SVG_NS}' viewBox='0 0 400 100'>{body}</svg>"
    return ET.fromstring(
        outline_text(svg, regular_font=_REPO_REGULAR_FONT, bold_font=_REPO_BOLD_FONT)
    )


def _outline_paths(body: str) -> list[str]:
    return [path.attrib["d"] for path in _outline(body).iter(f"{{{_SVG_NS}}}path")]


def test_outline_text_replaces_text_with_glyph_paths_that_keep_inherited_paint() -> None:
    root = _outline(
        "<g fill='#f8fafc' font-size='12'><text x='10' y='20' opacity='0.5'>Hi</text></g>"
    )

    assert not list(root.iter(f"{{{_SVG_NS}}}text"))
    group = root.find(f"{{{_SVG_NS}}}g")
    assert group is not None
    [path] = list(group)
    assert path.tag == f"{{{_SVG_NS}}}path"
    assert path.attrib["d"].startswith("M")
    assert path.attrib["opacity"] == "0.5"
    assert not {"x", "y", "font-size", "font-family"} & path.attrib.keys()


def test_outline_text_places_glyphs_by_text_anchor() -> None:
    from fontTools.ttLib import TTFont

    font = TTFont(_REPO_REGULAR_FONT)
    cmap = font.getBestCmap()
    advance_total = sum(font["hmtx"].metrics[cmap[ord(character)]][0] for character in "Hello")
    width = advance_total * (10 / font["head"].unitsPerEm)

    start = _outline_paths("<text x='0' y='50' font-size='10'>Hello</text>")
    middle = _outline_paths(
        f"<text x='{width / 2!r}' y='50' font-size='10' text-anchor='middle'>Hello</text>"
    )
    end = _outline_paths(
        f"<text x='{width!r}' y='50' font-size='10' text-anchor='end'>Hello</text>"
    )

    assert start == middle == end
    assert start != _outline_paths("<text x='1' y='50' font-size='10'>Hello</text>")


def test_outline_text_inherits_text_properties_from_groups() -> None:
    inherited = _outline_paths(
        "<g font-size='20' font-weight='700' text-anchor='middle'><text x='50' y='40'>Ab</text></g>"
    )
    direct = _outline_paths(
        "<text x='50' y='40' font-size='20' font-weight='700' text-anchor='middle'>Ab</text>"
    )

    assert inherited == direct
    from_root = outline_text(
        f"<svg xmlns='{_SVG_NS}' font-size='20' font-weight='700' text-anchor='middle'>"
        "<text x='50' y='40'>Ab</text></svg>",
        regular_font=_REPO_REGULAR_FONT,
        bold_font=_REPO_BOLD_FONT,
    )
    assert [
        path.attrib["d"] for path in ET.fromstring(from_root).iter(f"{{{_SVG_NS}}}path")
    ] == direct


def test_outline_text_picks_the_font_face_the_browser_would() -> None:
    def outline(weight: str) -> list[str]:
        return _outline_paths(f"<text x='0' y='50' font-weight='{weight}'>Ag</text>")

    assert outline("600") == outline("700") == outline("bold")
    assert outline("400") == outline("500") == outline("normal")
    assert outline("700") != outline("400")


def test_outline_text_collapses_whitespace_and_keeps_paint_order() -> None:
    assert _outline_paths("<text x='0' y='50'>  a \n   b  </text>") == _outline_paths(
        "<text x='0' y='50'>a b</text>"
    )

    root = _outline(
        "<g><text x='0' y='9'>  </text><text x='0' y='50'>X</text><rect id='after'/></g>"
    )
    group = root.find(f"{{{_SVG_NS}}}g")
    assert group is not None
    assert [child.tag.rsplit("}", 1)[-1] for child in group] == ["path", "rect"]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<g letter-spacing='2'><text x='0' y='9'>a</text></g>", "letter-spacing"),
        ("<text x='0' y='9' dx='2'>a</text>", "dx"),
        ("<text x='0' y='9' class='label'>a</text>", "class"),
        ("<text x='0' y='9' style='font-size: 9px'>a</text>", "style"),
        (f"<text x='0' y='9'>a<tspan xmlns='{_SVG_NS}'>b</tspan></text>", "child elements"),
        ("<text x='0' y='9' font-family='Helvetica'>a</text>", "font family 'Helvetica'"),
        ("<text x='0' y='9'>\u6f22</text>", "U+6F22"),
        ("<text x='0 8' y='9'>ab</text>", "single number"),
        ("<text x='0' y='9' text-anchor='inherit'>a</text>", "text-anchor"),
    ],
)
def test_outline_text_refuses_text_it_cannot_reproduce(body: str, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        _outline(body)


def test_every_diagram_outlines_all_of_its_text() -> None:
    root = REPO_ROOT
    manifest = load_manifest(root / "docs" / "manifest.yaml", root)
    assert manifest.diagrams
    for diagram in manifest.diagrams:
        svg = render_svg(root / diagram.master, font_path=root / _REGULAR_FONT)
        texts = [
            text
            for text in ET.fromstring(svg).iter(f"{{{_SVG_NS}}}text")
            if "".join(text.itertext()).strip()
        ]
        outlined = ET.fromstring(
            outline_text(svg, regular_font=root / _REGULAR_FONT, bold_font=root / _BOLD_FONT)
        )

        assert texts, diagram.id
        assert not list(outlined.iter(f"{{{_SVG_NS}}}text")), diagram.id
        path_gain = len(list(outlined.iter(f"{{{_SVG_NS}}}path"))) - len(
            list(ET.fromstring(svg).iter(f"{{{_SVG_NS}}}path"))
        )
        assert path_gain == len(texts), diagram.id


def test_rendered_png_never_asks_the_system_for_a_font(tmp_path, monkeypatch) -> None:
    """CairoSVG ignores @font-face, so any text it draws uses a machine-specific font."""
    _require_cairosvg()
    import cairosvg.surface

    def refuse_system_font_text(*_args, **_kwargs):
        raise AssertionError("CairoSVG drew text with a system font")

    monkeypatch.setitem(cairosvg.surface.TAGS, "text", refuse_system_font_text)
    master = (
        f"<svg xmlns='{_SVG_NS}' viewBox='0 0 40 20'><rect width='40' height='20' fill='black'/>"
        "<text x='2' y='15' font-size='14' fill='white'>Hi</text></svg>"
    )
    with pytest.raises(AssertionError, match="system font"):
        svg_to_png(master, tmp_path / "control.png", width=40)

    font_dir = tmp_path / _FONT_DIR
    font_dir.mkdir(parents=True)
    for font in (_REGULAR_FONT, _BOLD_FONT):
        (font_dir / font.name).write_bytes((REPO_ROOT / font).read_bytes())
    (tmp_path / "docs" / "diagrams").mkdir(parents=True)
    (tmp_path / "docs" / "diagrams" / "d.html").write_text(master, encoding="utf-8")
    manifest = parse_manifest(
        textwrap.dedent(
            """
            surfaces: [site]
            numbering: per-doc
            sections: [{id: overview, title: O, source: docs/diagrams/d.html, diagrams: [system]}]
            diagrams: [{id: system, master: docs/diagrams/d.html}]
            """
        )
    )
    png_dir = tmp_path / "docs" / "diagrams" / "img"
    render_all(manifest, tmp_path, tmp_path / "generated", png_dir)

    with Image.open(png_dir / "system.png") as image:
        assert image.convert("L").getextrema()[1] > 128, "the outlined text was not drawn"
