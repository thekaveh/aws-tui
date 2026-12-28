"""Homebrew formula resource check used by the bump-homebrew release job."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.check_homebrew_resources import (
    compare,
    main,
    normalize_name,
    parse_formula_resources,
    parse_requirements,
)

LOCKED_RUNTIME = """\
# comment lines from uv export are ignored
regex==2026.12.19
python-dateutil==2.9.0.post0
backports-tarfile==1.2.0 ; python_full_version < '3.12'
cffi==2.1.1 ; platform_python_implementation != 'PyPy' and sys_platform == 'linux'
pywin32-ctypes==0.2.3 ; sys_platform == 'win32'
keyring==25.7.0 ; platform_python_implementation != 'PyPy' and implementation_name != 'PyPy'
"""

FORMULA = """\
class AwsTui < Formula
  desc "Terminal UI for AWS"
  url "https://files.pythonhosted.org/packages/source/t/thekaveh-aws-tui/thekaveh_aws_tui-0.9.0.tar.gz"
  sha256 "aaaa"

  resource "python-dateutil" do
    url "https://files.pythonhosted.org/packages/source/p/python-dateutil/python_dateutil-2.9.0.post0.tar.gz"
    sha256 "bbbb"
  end

  resource "regex" do
    url "https://files.pythonhosted.org/packages/source/r/regex/regex-2026.12.19.tar.gz"
    sha256 "cccc"
  end

  resource "keyring" do
    url "https://files.pythonhosted.org/packages/py3/k/keyring/keyring-25.7.0-py3-none-any.whl"
    sha256 "dddd"
  end

  def install
    virtualenv_install_with_resources
  end
end
"""


def test_requirements_keep_only_what_applies_to_macos_on_python_312() -> None:
    requirements = parse_requirements(LOCKED_RUNTIME, python_version="3.12")

    assert requirements == {
        "regex": "2026.12.19",
        "python-dateutil": "2.9.0.post0",
        "keyring": "25.7.0",
    }


def test_requirements_reject_a_marker_the_checker_does_not_understand() -> None:
    with pytest.raises(ValueError, match="unsupported marker"):
        parse_requirements("foo==1.0 ; os_name == 'nt'\n", python_version="3.12")


def test_requirements_reject_an_unpinned_line() -> None:
    with pytest.raises(ValueError, match="unpinned"):
        parse_requirements("foo>=1.0\n", python_version="3.12")


def test_formula_resources_read_name_and_version_from_each_url() -> None:
    resources = parse_formula_resources(FORMULA)

    assert resources == {
        "python-dateutil": "2.9.0.post0",
        "regex": "2026.12.19",
        "keyring": "25.7.0",
    }


def test_top_level_url_is_not_read_as_a_resource() -> None:
    assert "thekaveh-aws-tui" not in parse_formula_resources(FORMULA)


def test_matching_formula_has_no_problems() -> None:
    requirements = parse_requirements(LOCKED_RUNTIME, python_version="3.12")
    resources = parse_formula_resources(FORMULA)

    assert compare(requirements, resources) == []


def test_old_regex_resource_fails_the_comparison() -> None:
    stale = FORMULA.replace("regex-2026.12.19.tar.gz", "regex-2026.1.1.tar.gz")
    requirements = parse_requirements(LOCKED_RUNTIME, python_version="3.12")

    problems = compare(requirements, parse_formula_resources(stale))

    assert problems == [
        "regex: locked runtime requires 2026.12.19, formula resource is 2026.1.1",
    ]


def test_missing_and_extra_resources_both_fail() -> None:
    without_keyring = FORMULA.replace('resource "keyring"', 'resource "not-a-requirement"').replace(
        "keyring-25.7.0-py3-none-any.whl", "not_a_requirement-1.0-py3-none-any.whl"
    )
    requirements = parse_requirements(LOCKED_RUNTIME, python_version="3.12")

    problems = compare(requirements, parse_formula_resources(without_keyring))

    assert problems == [
        "keyring: locked runtime requires 25.7.0 but the formula has no resource block",
        "not-a-requirement: formula has resource 1.0 but the locked runtime does not require it",
    ]


def test_names_compare_under_pep503_normalization() -> None:
    assert (
        normalize_name("Python_DateUtil") == normalize_name("python-dateutil") == "python-dateutil"
    )


def test_main_exits_zero_when_resources_match(tmp_path: Path) -> None:
    formula = tmp_path / "aws-tui.rb"
    requirements = tmp_path / "runtime.txt"
    formula.write_text(FORMULA, encoding="utf-8")
    requirements.write_text(LOCKED_RUNTIME, encoding="utf-8")

    assert main(["--formula", str(formula), "--requirements", str(requirements)]) == 0


def test_main_exits_nonzero_for_a_stale_resource(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    formula = tmp_path / "aws-tui.rb"
    requirements = tmp_path / "runtime.txt"
    formula.write_text(
        FORMULA.replace("regex-2026.12.19.tar.gz", "regex-2026.1.1.tar.gz"), encoding="utf-8"
    )
    requirements.write_text(LOCKED_RUNTIME, encoding="utf-8")

    assert main(["--formula", str(formula), "--requirements", str(requirements)]) == 1
    err = capsys.readouterr().err
    assert "regex: locked runtime requires 2026.12.19" in err
    assert "regenerate" in err
