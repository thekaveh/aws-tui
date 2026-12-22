from __future__ import annotations

import json
import re
from pathlib import Path

from aws_tui.domain.transfer_journal import TransferJournal


def test_published_legacy_journal_examples_stay_out_of_recovery(tmp_path: Path) -> None:
    """The guides show legacy journal lines and say Recovery excludes them; check with the real reader."""
    repo_root = Path(__file__).parents[2]
    examples: list[tuple[Path, str]] = []
    for relative in ("docs/cookbook.md", "docs/recording-todo.md"):
        path = repo_root / relative
        records = re.findall(
            r'^\{"kind":"begin","transfer_id":.*\}$',
            path.read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        )
        assert records, f"no transfer journal example found in {relative}"
        examples.extend((path, record) for record in records)

    for index, (source, raw) in enumerate(examples):
        record = json.loads(raw)
        transfer_id = record["transfer_id"]
        # A malformed id would be skipped for that reason alone, not for its legacy schema.
        assert re.fullmatch(r"[0-9a-f]{16}", transfer_id), source
        assert "descriptor" not in record, source
        example_dir = tmp_path / str(index)
        example_dir.mkdir()
        (example_dir / f"{transfer_id}.jsonl").write_text(raw + "\n", encoding="utf-8")

        assert TransferJournal(base_dir=example_dir).load_history() == (), source
