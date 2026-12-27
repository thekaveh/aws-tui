"""Check that a Homebrew formula's resource blocks match the locked runtime requirements.

The bump-homebrew release job runs this with the system ``python3`` before it
opens a tap PR. The job rewrites only the formula's top-level ``url`` and
``sha256``, so a release that moves a runtime pin would otherwise ship old
resources. On a mismatch the job fails, and the resource blocks are regenerated
by hand. Standard library only.

Requirements come from ``uv export --locked --no-dev --no-emit-project
--no-hashes --no-annotate``. Environment markers in that output are evaluated
for macOS on the given Python version; an unknown marker fails the check.
"""

from __future__ import annotations

import argparse
import operator
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

TARGET_ENVIRONMENT = {
    "sys_platform": "darwin",
    "platform_python_implementation": "CPython",
    "implementation_name": "cpython",
}

_MARKER_CLAUSE = re.compile(
    r"""^\s*(?P<var>[a-z_]+)\s*(?P<op>==|!=|<=|>=|<|>)\s*(?P<q>['"])(?P<value>[^'"]*)(?P=q)\s*$"""
)
_RESOURCE_OPEN = re.compile(r'^\s*resource\s+"([^"]+)"\s+do\s*$')
_URL_LINE = re.compile(r'^\s*url\s+"([^"]+)"')
_BLOCK_END = re.compile(r"^\s*end\s*$")
_SEPARATORS = re.compile(r"[-_.]+")
_SDIST_SUFFIXES = (".tar.gz", ".tar.bz2", ".zip")


def normalize_name(name: str) -> str:
    return _SEPARATORS.sub("-", name).lower()


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


_OPERATORS: dict[str, Callable[[Any, Any], bool]] = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


def _marker_applies(marker: str, python_version: str) -> bool:
    if " or " in marker or "(" in marker:
        raise ValueError(f"unsupported marker: {marker!r}")
    for clause in marker.split(" and "):
        match = _MARKER_CLAUSE.match(clause)
        if match is None:
            raise ValueError(f"unsupported marker clause: {clause!r}")
        var, op, expected = match["var"], match["op"], match["value"]
        if var in ("python_version", "python_full_version"):
            left: Any = _version_tuple(python_version)
            right: Any = _version_tuple(expected)
        elif var in TARGET_ENVIRONMENT:
            left, right = TARGET_ENVIRONMENT[var], expected
        else:
            raise ValueError(f"unsupported marker variable: {var!r}")
        if not _OPERATORS[op](left, right):
            return False
    return True


def parse_requirements(text: str, python_version: str) -> dict[str, str]:
    """Return the normalized name -> pinned version for the target platform."""
    requirements: dict[str, str] = {}
    for raw in text.splitlines():
        line = re.split(r"\s+#", raw.strip(), maxsplit=1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            raise ValueError(f"unexpected option line: {raw!r}")
        requirement, _, marker = line.partition(";")
        if marker.strip() and not _marker_applies(marker.strip(), python_version):
            continue
        name, sep, version = requirement.partition("==")
        name = name.split("[", 1)[0].strip()
        version = version.strip()
        if not sep or not name or not version:
            raise ValueError(f"unpinned requirement: {raw!r}")
        key = normalize_name(name)
        if requirements.get(key, version) != version:
            raise ValueError(f"conflicting pins for {key}")
        requirements[key] = version
    return requirements


def _version_from_url(url: str, name: str) -> str:
    filename = url.rsplit("/", 1)[-1]
    if filename.endswith(".whl"):
        parts = filename[: -len(".whl")].split("-")
        if len(parts) < 5:
            raise ValueError(f"resource {name!r} has an unrecognised wheel name: {filename!r}")
        package, version = parts[0], parts[1]
    else:
        suffix = next((s for s in _SDIST_SUFFIXES if filename.endswith(s)), None)
        if suffix is None:
            raise ValueError(f"resource {name!r} has an unrecognised archive: {filename!r}")
        package, sep, version = filename[: -len(suffix)].rpartition("-")
        if not sep:
            raise ValueError(f"resource {name!r} has no version in {filename!r}")
    if normalize_name(package) != normalize_name(name):
        raise ValueError(f"resource {name!r} points at a different package: {package!r}")
    return version


def parse_formula_resources(text: str) -> dict[str, str]:
    """Return the normalized name -> version of each ``resource`` block."""
    resources: dict[str, str] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        opened = _RESOURCE_OPEN.match(lines[index])
        index += 1
        if opened is None:
            continue
        name = opened.group(1)
        url: str | None = None
        while index < len(lines) and _BLOCK_END.match(lines[index]) is None:
            match = _URL_LINE.match(lines[index])
            if match is not None and url is None:
                url = match.group(1)
            index += 1
        index += 1
        if url is None:
            raise ValueError(f"resource {name!r} has no url")
        key = normalize_name(name)
        if key in resources:
            raise ValueError(f"duplicate resource block for {key}")
        resources[key] = _version_from_url(url, name)
    return resources


def compare(requirements: dict[str, str], resources: dict[str, str]) -> list[str]:
    problems: list[str] = []
    for name in sorted(requirements.keys() | resources.keys()):
        required = requirements.get(name)
        declared = resources.get(name)
        if required is None:
            problems.append(
                f"{name}: formula has resource {declared} but the locked runtime does not require it"
            )
        elif declared is None:
            problems.append(
                f"{name}: locked runtime requires {required} but the formula has no resource block"
            )
        elif required != declared:
            problems.append(
                f"{name}: locked runtime requires {required}, formula resource is {declared}"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--formula", type=Path, required=True)
    parser.add_argument("--requirements", type=Path, required=True)
    parser.add_argument("--python-version", default="3.12")
    args = parser.parse_args(argv)
    try:
        requirements = parse_requirements(
            args.requirements.read_text(encoding="utf-8"), args.python_version
        )
        resources = parse_formula_resources(args.formula.read_text(encoding="utf-8"))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    problems = compare(requirements, resources)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        print(
            "error: regenerate the resource blocks for these packages by hand, "
            "then re-run this check before opening the tap PR",
            file=sys.stderr,
        )
        return 1
    print(f"formula resources match {len(requirements)} locked runtime requirements")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
