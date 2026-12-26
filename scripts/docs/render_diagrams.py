"""Render diagram HTML masters to SVG and PNG.

Each diagram writes an SVG to the site build directory, and an SVG and a PNG to
docs/diagrams/img/. The committed PNGs feed the wiki. check_committed_assets
compares both committed copies against a fresh render.
"""

from __future__ import annotations

import argparse
import base64
import re
import sys
import tempfile
from html.entities import html5
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from scripts.docs.manifest import Manifest, load_manifest

if TYPE_CHECKING:
    from collections.abc import Callable

    from fontTools.ttLib import TTFont

_SVG_RE = re.compile(r"<svg[\s\S]*?</svg>", re.IGNORECASE)
# Named entities that are NOT valid in standalone XML (exclude the 5 XML
# built-ins and numeric entities).
_ENTITY_RE = re.compile(r"&(?!amp;|lt;|gt;|quot;|apos;|#)[a-zA-Z][a-zA-Z0-9]*;")
_XML_ENTITY_ESCAPES = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&apos;",
}
_FONT_FAMILY = "Fira Code Embedded"
_SVG_NS = "http://www.w3.org/2000/svg"
_TEXT_TAG = f"{{{_SVG_NS}}}text"
# Inherited text properties the outliner reproduces, with their SVG initial values.
# The font family comes from the `svg { font-family: ... }` rule in render_svg().
_TEXT_DEFAULTS = {
    "font-family": _FONT_FAMILY,
    "font-size": "16",
    "font-weight": "400",
    "text-anchor": "start",
}
# Text attributes the outliner does not reproduce. A diagram that needs one must
# teach outline_text() about it; otherwise the PNG would silently differ from the SVG.
_UNSUPPORTED_TEXT_ATTRIBUTES = frozenset(
    {
        "alignment-baseline",
        "baseline-shift",
        "class",
        "direction",
        "dominant-baseline",
        "dx",
        "dy",
        "font",
        "font-stretch",
        "font-style",
        "font-variant",
        "lengthAdjust",
        "letter-spacing",
        "rotate",
        "style",
        "textLength",
        "word-spacing",
        "writing-mode",
        "{http://www.w3.org/XML/1998/namespace}space",
    }
)


def _same_png_pixels(
    left: bytes,
    right: bytes,
    *,
    max_changed_ratio: float = 0.001,
    max_rms: float = 3.0,
) -> bool:
    """Compare rendered output while allowing tiny Cairo antialiasing drift."""
    from PIL import Image, ImageChops, ImageStat

    try:
        with Image.open(BytesIO(left)) as left_image, Image.open(BytesIO(right)) as right_image:
            if left_image.mode != right_image.mode or left_image.size != right_image.size:
                return False
            difference = ImageChops.difference(
                left_image.convert("RGBA"),
                right_image.convert("RGBA"),
            )
            channels = difference.split()
            maximum = channels[0]
            for channel in channels[1:]:
                maximum = ImageChops.lighter(maximum, channel)
            changed_pixels = difference.width * difference.height - maximum.histogram()[0]
            changed_ratio = changed_pixels / (difference.width * difference.height)
            maximum_rms = max(ImageStat.Stat(difference).rms)
            return changed_ratio <= max_changed_ratio and maximum_rms <= max_rms
    except (OSError, ValueError):
        return False


def _same_committed_png(left: bytes, right: bytes) -> bool:
    """Allow bounded raster-backend drift without accepting visual changes."""
    return _same_png_pixels(
        left,
        right,
        max_changed_ratio=0.05,
        max_rms=21.0,
    )


def _replace_named_entity(match: re.Match[str]) -> str:
    entity = match.group(0)
    entity_name = entity[1:]
    if entity_name not in html5:
        raise ValueError(f"unknown named HTML entity in SVG: {entity}")
    return "".join(_XML_ENTITY_ESCAPES.get(char, char) for char in html5[entity_name])


def extract_svg(html_text: str) -> str:
    m = _SVG_RE.search(html_text)
    if not m:
        raise ValueError("no <svg> found in diagram master")
    svg = m.group(0)
    return _ENTITY_RE.sub(_replace_named_entity, svg)


def render_svg(master_path: str | Path, *, font_path: str | Path) -> str:
    """Render one HTML master to the canonical standalone SVG serialization."""
    svg = extract_svg(Path(master_path).read_text(encoding="utf-8"))
    regular_font_path = Path(font_path)
    bold_font_path = regular_font_path.with_name("FiraCode-Bold.ttf")
    encoded_regular_font = base64.b64encode(regular_font_path.read_bytes()).decode("ascii")
    encoded_bold_font = base64.b64encode(bold_font_path.read_bytes()).decode("ascii")
    font_style = (
        '<style type="text/css">'
        f'@font-face {{ font-family: "{_FONT_FAMILY}"; '
        f'src: url("data:font/ttf;base64,{encoded_regular_font}") format("truetype"); '
        "font-style: normal; font-weight: 400; }"
        f'@font-face {{ font-family: "{_FONT_FAMILY}"; '
        f'src: url("data:font/ttf;base64,{encoded_bold_font}") format("truetype"); '
        "font-style: normal; font-weight: 600 700; }"
        f'svg {{ font-family: "{_FONT_FAMILY}", monospace; }}'
        "</style>"
    )
    svg = svg.replace(">", f">{font_style}", 1)
    return f"{svg}\n"


def _atomic_write_bytes(out_path: str | Path, content: bytes) -> None:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent,
            prefix=f".{out_path.name}.",
            delete=False,
        ) as temp_file:
            temp_file.write(content)
            temp_path = Path(temp_file.name)
        temp_path.chmod(0o644)
        temp_path.replace(out_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def write_svg(out_path: str | Path, svg: str) -> None:
    _atomic_write_bytes(out_path, svg.encode("utf-8"))


def outline_text(svg: str, *, regular_font: str | Path, bold_font: str | Path) -> str:
    """Replace every text element with Fira Code glyph outlines.

    CairoSVG ignores the embedded ``@font-face`` fonts and asks the system for the
    family by name, so raster text otherwise uses whatever font the machine
    substitutes (Helvetica on macOS, another font on Linux). Outlines draw the
    same on every machine, so the committed PNGs match a render anywhere.
    """
    from fontTools.ttLib import TTFont

    loaded: dict[bool, TTFont] = {}

    def font_for(bold: bool) -> TTFont:
        if bold not in loaded:
            loaded[bold] = TTFont(bold_font if bold else regular_font)
        return loaded[bold]

    ET.register_namespace("", _SVG_NS)
    root = ET.fromstring(svg)
    _outline_children(
        root,
        _text_properties(_TEXT_DEFAULTS, root),
        frozenset(_UNSUPPORTED_TEXT_ATTRIBUTES & root.attrib.keys()),
        font_for,
    )
    return ET.tostring(root, encoding="unicode")


def _text_properties(inherited: dict[str, str], element: ET.Element) -> dict[str, str]:
    own = {name: element.attrib[name] for name in _TEXT_DEFAULTS if name in element.attrib}
    return {**inherited, **own}


def _outline_children(
    parent: ET.Element,
    inherited: dict[str, str],
    unsupported: frozenset[str],
    font_for: Callable[[bool], TTFont],
) -> None:
    for child in list(parent):
        properties = _text_properties(inherited, child)
        child_unsupported = unsupported | (_UNSUPPORTED_TEXT_ATTRIBUTES & child.attrib.keys())
        if child.tag != _TEXT_TAG:
            _outline_children(child, properties, child_unsupported, font_for)
            continue
        if child_unsupported:
            raise ValueError(
                "diagram text uses attributes the PNG outliner does not support: "
                + ", ".join(sorted(child_unsupported))
            )
        if len(child):
            raise ValueError("diagram text with child elements is not supported by the outliner")
        outline = _text_outline(child, properties, font_for)
        position = list(parent).index(child)
        parent.remove(child)
        if outline is not None:
            parent.insert(position, outline)


def _text_outline(
    text: ET.Element,
    properties: dict[str, str],
    font_for: Callable[[bool], TTFont],
) -> ET.Element | None:
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen

    content = " ".join((text.text or "").split())
    if not content:
        return None
    family = properties["font-family"].split(",")[0].strip().strip("\"'")
    if family != _FONT_FAMILY:
        raise ValueError(
            f"diagram text uses font family {family!r}; only {_FONT_FAMILY!r} is outlined"
        )
    font = font_for(_is_bold(properties["font-weight"]))
    cmap = font.getBestCmap()
    unsupported = next((character for character in content if ord(character) not in cmap), None)
    if unsupported is not None:
        raise ValueError(f"diagram font does not support glyph U+{ord(unsupported):04X}")
    glyph_set = font.getGlyphSet()
    advances = font["hmtx"].metrics
    scale = _svg_number(properties["font-size"], "font-size") / font["head"].unitsPerEm
    glyph_names = [cmap[ord(character)] for character in content]
    width = sum(advances[name][0] for name in glyph_names) * scale
    anchor_offsets = {"start": 0.0, "middle": width / 2, "end": width}
    anchor = properties["text-anchor"]
    if anchor not in anchor_offsets:
        raise ValueError(f"diagram text uses unsupported text-anchor {anchor!r}")
    cursor = _svg_number(text.attrib.get("x", "0"), "x") - anchor_offsets[anchor]
    baseline = _svg_number(text.attrib.get("y", "0"), "y")

    pen = SVGPathPen(glyph_set)
    for name in glyph_names:
        glyph_set[name].draw(TransformPen(pen, (scale, 0.0, 0.0, -scale, cursor, baseline)))
        cursor += advances[name][0] * scale
    kept = {
        name: value
        for name, value in text.attrib.items()
        if name not in {"x", "y"} and name not in _TEXT_DEFAULTS
    }
    return ET.Element(f"{{{_SVG_NS}}}path", {**kept, "d": pen.getCommands()})


def _is_bold(weight: str) -> bool:
    """Match the two @font-face weights the way CSS font matching does."""
    if weight in {"bold", "bolder"}:
        return True
    if weight in {"normal", "lighter"}:
        return False
    return _svg_number(weight, "font-weight") >= 600


def _svg_number(value: str, name: str) -> float:
    try:
        return float(value.strip().removesuffix("px"))
    except ValueError:
        raise ValueError(f"diagram text {name} {value!r} is not a single number") from None


def svg_to_png(svg: str, out_path: str | Path, *, width: int = 3200) -> None:
    import cairosvg  # lazy — only needed when rasterizing

    png = cairosvg.svg2png(
        bytestring=svg.encode("utf-8"),
        output_width=width,
    )
    if png is None:
        raise RuntimeError("CairoSVG did not return PNG bytes")
    _atomic_write_bytes(out_path, png)


def render_all(
    manifest: Manifest,
    repo_root: str | Path,
    site_img_dir: str | Path,
    png_dir: str | Path,
) -> None:
    repo_root = Path(repo_root)
    site_img_dir = Path(site_img_dir)
    png_dir = Path(png_dir)
    site_img_dir.mkdir(parents=True, exist_ok=True)
    png_dir.mkdir(parents=True, exist_ok=True)
    font_path = repo_root / "assets" / "fonts" / "fira-code" / "FiraCode-Regular.ttf"
    for d in manifest.diagrams:
        svg = render_svg(repo_root / d.master, font_path=font_path)
        write_svg(site_img_dir / f"{d.id}.svg", svg)
        write_svg(png_dir / f"{d.id}.svg", svg)
        outlined = outline_text(
            svg,
            regular_font=font_path,
            bold_font=font_path.with_name("FiraCode-Bold.ttf"),
        )
        svg_to_png(outlined, png_dir / f"{d.id}.png")


def check_committed_assets(manifest: Manifest, repo_root: str | Path) -> list[str]:
    """Return committed diagram assets that differ from a fresh render."""
    repo_root = Path(repo_root)
    committed_dir = repo_root / "docs" / "diagrams" / "img"
    expected_names = {
        f"{diagram.id}.{suffix}" for diagram in manifest.diagrams for suffix in ("svg", "png")
    }

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)
        rendered_dir = temp_root / "committed"
        render_all(manifest, repo_root, temp_root / "site", rendered_dir)

        mismatches: list[str] = []
        for name in sorted(expected_names):
            committed = committed_dir / name
            rendered = rendered_dir / name
            if not committed.is_file():
                mismatches.append(name)
                continue
            committed_bytes = committed.read_bytes()
            rendered_bytes = rendered.read_bytes()
            if name.endswith(".png"):
                matches = _same_committed_png(committed_bytes, rendered_bytes)
            else:
                matches = committed_bytes == rendered_bytes
            if not matches:
                mismatches.append(name)

        for asset in committed_dir.iterdir() if committed_dir.is_dir() else ():
            if (
                asset.is_file()
                and asset.suffix in {".svg", ".png"}
                and asset.name not in expected_names
            ):
                mismatches.append(asset.name)
        return sorted(mismatches)


def copy_assets(repo_root: str | Path, wiki_img_dir: str | Path) -> None:
    src = Path(repo_root) / "docs" / "diagrams" / "img"
    dst = Path(wiki_img_dir)
    dst.mkdir(parents=True, exist_ok=True)
    if not src.is_dir():
        return
    # PNGs only. The generated wiki markdown embeds `img/<name>.png` and never
    # references an SVG, but copying both pushed ~5 MB of dead bytes into the
    # wiki's own git repository on every sync -- and the wiki is a separate
    # repository, so that weight is permanent history there.
    for asset in src.glob("*.png"):
        _atomic_write_bytes(dst / asset.name, asset.read_bytes())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail when committed diagram assets differ from a fresh render",
    )
    args = parser.parse_args(argv)
    repo_root = Path.cwd()
    manifest = load_manifest(repo_root / "docs" / "manifest.yaml", repo_root)
    if args.check:
        mismatches = check_committed_assets(manifest, repo_root)
        if mismatches:
            print(
                "stale or unexpected committed diagram assets: " + ", ".join(mismatches),
                file=sys.stderr,
            )
            print("run `make docs-diagrams` to regenerate them", file=sys.stderr)
            return 1
        return 0
    render_all(
        manifest,
        repo_root,
        repo_root / "generated" / "site" / "assets" / "img",
        repo_root / "docs" / "diagrams" / "img",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
