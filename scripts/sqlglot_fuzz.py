"""Compare two sqlglot installs on the lexing and parsing that the read-only Athena check uses.

Run it before any sqlglot update, with an older release as the control (docs/contract-ledger.md,
section 20):

    .venv/bin/python -P scripts/sqlglot_fuzz.py --control <ROOT> --candidate <ROOT> [--count N]

A ROOT is a directory that holds a ``sqlglot`` package, such as one made with
``uv pip install --target <ROOT> sqlglot==<version>``. This script installs nothing. Each ROOT
runs in its own interpreter, and the script refuses a ROOT whose sqlglot it cannot load from
that directory.

Every generated text is tokenized with the Athena dialect and parsed with ``read="athena"``,
the two calls that ``aws_tui.domain.sql_policy`` makes. The installs must agree on every text.
A mismatch is a difference to explain, not a proven bypass: this script runs neither the policy
nor an engine.

Exit status: 0 when every text agrees, 1 on any mismatch, 2 for a usage or root error.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXIT_CLEAN = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2

DEFAULT_COUNT = 20_000
DEFAULT_SEED = 1
DEFAULT_REPORT_LIMIT = 20
# Texts per worker run. Each chunk runs each install once, which bounds memory on large runs.
CHUNK_SIZE = 5_000

# Snippets where sqlglot and an engine lex differently: comment forms (nested, hinted,
# Jinja-style and unterminated), quoting and escape strings, dollar quotes, multi-word keywords
# across comments, and the SHOW, DESCRIBE and EXPLAIN command words.
_LEADS = ("", "SELECT 1 ", "SHOW ", "DESCRIBE ", "EXPLAIN ", "WITH w AS (", "CREATE ", "/* x */ ")
_FRAGMENTS = (
    "SELECT",
    "select",
    "FROM",
    "WHERE",
    "GROUP",
    "BY",
    "ORDER",
    "UNION",
    "ALL",
    "AS",
    "INSERT",
    "INTO",
    "DROP",
    "TABLE",
    "TABLES",
    "SHOW",
    "EXPLAIN",
    "DESCRIBE",
    "COLUMNS",
    "1",
    "0x1F",
    "1e3",
    "x",
    "tbl",
    '"quoted id"',
    "`back`",
    "'str'",
    "'it''s'",
    "E'esc'",
    "$$dollar$$",
    "$tag$x$tag$",
    "--line\n",
    "-- dash\n",
    "/* block */",
    "/*/* nested */ */",
    "/* a /* b */ c */",
    "/*+ hint */",
    "{# jinja #}",
    "{# unclosed",
    "*",
    ",",
    "(",
    ")",
    ".",
    ";",
    "=",
    "+",
    "||",
    "::",
    "{",
    "}",
    "[",
    "]",
    "?",
    ":",
    "\\",
    "@",
    "#",
    "%",
    "\u00e9",
    " ",
    "  ",
    "\n",
    "\t",
)

Snapshot = dict[str, Any]


class RootError(Exception):
    """A ROOT that does not provide the sqlglot package to compare."""


@dataclass(frozen=True)
class Mismatch:
    index: int
    text: str
    control: Snapshot
    candidate: Snapshot


def generate_texts(seed: int, count: int) -> list[str]:
    """The same texts for the same seed, so two runs can be compared exactly."""
    rng = random.Random(seed)
    texts: list[str] = []
    for _ in range(count):
        lead = rng.choice(_LEADS)
        body = rng.choices(_FRAGMENTS, k=rng.randint(1, 24))
        texts.append(lead + "".join(body))
    return texts


def snapshot(text: str) -> Snapshot:
    """What the installed sqlglot makes of one text, as plain data."""
    import sqlglot
    from sqlglot import Dialect

    record: Snapshot = {}
    try:
        tokens = Dialect.get_or_raise("athena").tokenizer().tokenize(text)
        record["tokens"] = [
            [token.token_type.name, token.text, token.start, token.end] for token in tokens
        ]
    except Exception as exc:  # the check refuses every failure here, so the type is the result
        record["tokens_error"] = type(exc).__name__
    try:
        statements = sqlglot.parse(text, read="athena", error_message_context=0)
        record["statements"] = [type(statement).__name__ for statement in statements]
    except Exception as exc:
        record["parse_error"] = type(exc).__name__
    return record


def compare(
    control: Sequence[Mapping[str, Any]],
    candidate: Sequence[Mapping[str, Any]],
    texts: Sequence[str],
    *,
    first_index: int = 0,
) -> list[Mismatch]:
    """Every text whose two snapshots differ, in order. Equal snapshots are not reported."""
    if not len(control) == len(candidate) == len(texts):
        raise ValueError("control, candidate and texts need one snapshot per text")
    return [
        Mismatch(first_index + index, text, dict(left), dict(right))
        for index, (text, left, right) in enumerate(zip(texts, control, candidate, strict=True))
        if left != right
    ]


def run_root(root: Path, texts: Sequence[str]) -> tuple[str, list[Snapshot]]:
    """Run one install over ``texts`` in its own interpreter; return its version and snapshots."""
    root = root.resolve()
    completed = subprocess.run(
        [sys.executable, "-P", str(Path(__file__).resolve()), "--worker"],
        input=json.dumps(list(texts)),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(root)},
        check=False,
    )
    if completed.returncode != 0:
        raise RootError(f"{root}: the worker failed: {completed.stderr.strip()[-500:]}")
    payload = json.loads(completed.stdout)
    module = Path(payload["module"])
    if not module.is_relative_to(root):
        raise RootError(f"{root}: sqlglot was imported from {module}, not from this root")
    return str(payload["version"]), list(payload["snapshots"])


def _worker() -> int:
    import sqlglot

    texts = json.load(sys.stdin)
    json.dump(
        {
            "module": str(Path(sqlglot.__file__).resolve()),
            "version": str(getattr(sqlglot, "__version__", "unknown")),
            "snapshots": [snapshot(text) for text in texts],
        },
        sys.stdout,
    )
    return EXIT_CLEAN


def _clip(value: object, limit: int = 300) -> str:
    rendered = json.dumps(value)
    return rendered if len(rendered) <= limit else rendered[: limit - 3] + "..."


def _describe(mismatch: Mismatch) -> str:
    keys = sorted(set(mismatch.control) | set(mismatch.candidate))
    lines = [f"MISMATCH #{mismatch.index}: text={mismatch.text!r}"]
    for key in keys:
        left, right = mismatch.control.get(key), mismatch.candidate.get(key)
        if left != right:
            lines.append(f"  {key}: control={_clip(left)} candidate={_clip(right)}")
    return "\n".join(lines)


def _second_statements(snapshots: Sequence[Snapshot]) -> int:
    return sum(1 for record in snapshots if len(record.get("statements", ())) > 1)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare two sqlglot installs over generated texts."
    )
    parser.add_argument("--control", type=Path, help="root of the older sqlglot install")
    parser.add_argument("--candidate", type=Path, help="root of the sqlglot install to adopt")
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COUNT,
        help=f"texts to generate (default {DEFAULT_COUNT})",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="generator seed")
    parser.add_argument(
        "--report-limit",
        type=int,
        default=DEFAULT_REPORT_LIMIT,
        help=f"mismatches to print in full (default {DEFAULT_REPORT_LIMIT})",
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.worker:
        return _worker()
    if args.control is None or args.candidate is None:
        parser.error("--control and --candidate are both required")
    if args.count < 1:
        parser.error("--count must be at least 1")
    if args.report_limit < 0:
        parser.error("--report-limit cannot be negative")
    for flag, root in (("--control", args.control), ("--candidate", args.candidate)):
        if not root.is_dir():
            print(f"error: {flag} is not a directory: {root}", file=sys.stderr)
            return EXIT_USAGE

    texts = generate_texts(args.seed, args.count)
    mismatches: list[Mismatch] = []
    control_version = candidate_version = ""
    control_second = candidate_second = 0
    try:
        for start in range(0, len(texts), CHUNK_SIZE):
            chunk = texts[start : start + CHUNK_SIZE]
            control_version, control = run_root(args.control, chunk)
            candidate_version, candidate = run_root(args.candidate, chunk)
            control_second += _second_statements(control)
            candidate_second += _second_statements(candidate)
            mismatches.extend(compare(control, candidate, chunk, first_index=start))
    except RootError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    print(f"control:   sqlglot {control_version} at {args.control}")
    print(f"candidate: sqlglot {candidate_version} at {args.candidate}")
    print(f"texts: {len(texts)} (seed {args.seed})")
    print(f"second statements: control {control_second}, candidate {candidate_second}")
    for mismatch in mismatches[: args.report_limit]:
        print(_describe(mismatch))
    hidden = len(mismatches) - args.report_limit
    if hidden > 0:
        print(f"... {hidden} more mismatches not shown (raise --report-limit)")
    print(f"mismatches: {len(mismatches)}")
    return EXIT_MISMATCH if mismatches else EXIT_CLEAN


if __name__ == "__main__":
    raise SystemExit(main())
