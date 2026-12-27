"""The project opening is one source (docs/opener.yaml), stamped into every entry page.

The length rule is the house style: a summary of 100-150 words in two paragraphs,
each of 75 words or fewer. The stamp replaces only the text between the markers.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.docs.build_docs import render_wiki
from scripts.docs.manifest import load_manifest
from scripts.docs.opener import (
    END,
    START,
    OpeningError,
    load_opening,
    opening_drift,
    render_opening,
    stamp,
    stamp_entry_pages,
    word_count,
)

REPO_ROOT = Path(__file__).parents[2]
OPENER_SOURCE = REPO_ROOT / "docs" / "opener.yaml"


def _write_source(tmp_path: Path, **overrides: str) -> Path:
    """Copy the real source into ``tmp_path``, with the given top-level lines replaced."""
    text = OPENER_SOURCE.read_text(encoding="utf-8")
    for key, replacement in overrides.items():
        lines = text.splitlines(keepends=True)
        index = next(i for i, line in enumerate(lines) if line.startswith(f"{key}:"))
        lines[index] = replacement
        text = "".join(lines)
    path = tmp_path / "docs" / "opener.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_opener_source_loads_and_its_poster_exists() -> None:
    opening = load_opening(OPENER_SOURCE)

    assert opening.poster == "assets/aws-tui-poster.png"
    assert (REPO_ROOT / opening.poster).is_file()
    assert opening.tagline == "A terminal interface for AWS and S3-compatible storage"


def test_summary_is_100_to_150_words_in_two_paragraphs_of_75_or_fewer() -> None:
    summary = load_opening(OPENER_SOURCE).summary

    assert len(summary) == 2
    counts = [word_count(paragraph) for paragraph in summary]
    assert 100 <= sum(counts) <= 150, counts
    assert all(count <= 75 for count in counts), counts


def test_word_count_follows_the_house_rules() -> None:
    # Link text counts, link targets and tags do not, and a token needs a letter or digit.
    assert word_count("A [link](https://x.example) and <em>tags</em> — 1") == 5


def _with_summary(tmp_path: Path, paragraphs: list[str]) -> Path:
    """Write the real source with its summary block replaced by ``paragraphs``."""
    text = OPENER_SOURCE.read_text(encoding="utf-8")
    before, _, rest = text.partition("summary: |\n")
    _, _, after = rest.partition("poster:")
    block = "".join(f"  {paragraph}\n\n" for paragraph in paragraphs).rstrip("\n") + "\n"
    path = tmp_path / "opener.yaml"
    path.write_text(before + "summary: |\n" + block + "poster:" + after, encoding="utf-8")
    return path


def test_summary_outside_100_to_150_words_is_rejected(tmp_path: Path) -> None:
    too_long = _with_summary(tmp_path, [" ".join(["word"] * 100), " ".join(["word"] * 60)])

    with pytest.raises(OpeningError, match="160 words; it must have 100-150"):
        load_opening(too_long)


def test_badges_that_are_not_a_list_are_reported_not_crashed(tmp_path: Path) -> None:
    text = OPENER_SOURCE.read_text(encoding="utf-8")
    path = tmp_path / "opener.yaml"
    path.write_text(text.partition("badges:\n")[0] + "badges: null\n", encoding="utf-8")

    with pytest.raises(OpeningError, match="badges must be a list of groups"):
        load_opening(path)


def test_summary_paragraph_over_75_words_is_rejected(tmp_path: Path) -> None:
    lopsided = _with_summary(tmp_path, [" ".join(["word"] * 80), " ".join(["word"] * 40)])

    with pytest.raises(OpeningError, match="at most 75 words"):
        load_opening(lopsided)


def test_summary_needs_exactly_two_paragraphs(tmp_path: Path) -> None:
    single = _with_summary(tmp_path, [" ".join(["word"] * 120)])

    with pytest.raises(OpeningError, match="exactly two paragraphs"):
        load_opening(single)


def test_status_badges_must_follow_every_tech_stack_group(tmp_path: Path) -> None:
    head, _, status = OPENER_SOURCE.read_text(encoding="utf-8").partition("  - group: Status")
    status_group = "  - group: Status" + status
    first_stack_group = head.index("  - group: Runtime and tools")
    reordered = head[:first_stack_group] + status_group + head[first_stack_group:]
    path = tmp_path / "opener.yaml"
    path.write_text(reordered, encoding="utf-8")

    with pytest.raises(OpeningError, match="status badge groups must come after"):
        load_opening(path)


def test_stamp_replaces_only_the_marked_region() -> None:
    opening = load_opening(OPENER_SOURCE)
    block = render_opening(opening, "assets/aws-tui-poster.png")
    page = f"# Old\n\nintro\n\n{START}\nstale\n{END}\n\n## 1. Next\n"

    stamped = stamp(page, block)

    assert stamped == f"# Old\n\nintro\n\n{block}\n\n## 1. Next\n"
    assert stamp(stamped, block) == stamped


def test_stamp_requires_exactly_one_marker_pair() -> None:
    with pytest.raises(OpeningError, match="opening:start"):
        stamp("# No markers here\n", "block")


def test_stamp_entry_pages_then_drift_check_round_trip(tmp_path: Path) -> None:
    _write_source(tmp_path)
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "aws-tui-poster.png").write_bytes(b"png")
    marked = f"{START}\n{END}\n\n## 1. Body\n"
    (tmp_path / "README.md").write_text(marked, encoding="utf-8")
    (tmp_path / "docs" / "index.md").write_text(marked, encoding="utf-8")

    assert opening_drift(tmp_path) != []  # the markers are empty, so both pages are stale

    stamp_entry_pages(tmp_path)

    assert opening_drift(tmp_path) == []
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    index = (tmp_path / "docs" / "index.md").read_text(encoding="utf-8")
    assert 'src="assets/aws-tui-poster.png"' in readme
    assert 'src="../assets/aws-tui-poster.png"' in index
    assert readme.endswith("## 1. Body\n")


def test_drift_names_the_stale_page_and_a_missing_poster(tmp_path: Path) -> None:
    _write_source(tmp_path)
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "aws-tui-poster.png").write_bytes(b"png")
    markers_only = f"{START}\n{END}\n"
    (tmp_path / "README.md").write_text(markers_only, encoding="utf-8")
    (tmp_path / "docs" / "index.md").write_text(markers_only, encoding="utf-8")
    stamp_entry_pages(tmp_path)
    (tmp_path / "docs" / "index.md").write_text(
        (tmp_path / "docs" / "index.md")
        .read_text(encoding="utf-8")
        .replace("A terminal interface", "An edited tagline"),
        encoding="utf-8",
    )
    (tmp_path / "assets" / "aws-tui-poster.png").unlink()

    messages = opening_drift(tmp_path)

    assert any(message.startswith("assets/aws-tui-poster.png: the poster") for message in messages)
    assert any(message.startswith("docs/index.md: the opening differs") for message in messages)
    assert not any(message.startswith("README.md") for message in messages)


def _region(page: str) -> str:
    """Return the opening block of a page, markers included."""
    return page[page.index(START) : page.index(END) + len(END)]


def test_entry_pages_carry_the_opening_from_the_source() -> None:
    opening = load_opening(OPENER_SOURCE)
    # The README sits at the root; the landing source sits one folder down in docs/.
    for rel, poster in (
        ("README.md", "assets/aws-tui-poster.png"),
        ("docs/index.md", "../assets/aws-tui-poster.png"),
    ):
        page = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert _region(page) == render_opening(opening, poster), rel


def test_wiki_home_inherits_the_opening_from_the_landing_source(tmp_path: Path) -> None:
    opening = load_opening(OPENER_SOURCE)
    manifest = load_manifest(REPO_ROOT / "docs" / "manifest.yaml", REPO_ROOT)

    render_wiki(manifest, REPO_ROOT, tmp_path / "wiki")

    home = (tmp_path / "wiki" / "Home.md").read_text(encoding="utf-8")
    assert _region(home) == render_opening(opening, "img/aws-tui-poster.png")


def test_repository_opening_has_no_drift() -> None:
    assert opening_drift(REPO_ROOT) == []
