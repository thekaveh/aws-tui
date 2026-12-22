"""Bounded ASCII leaves for operation-owned sibling entries."""

from __future__ import annotations

import re
from typing import Literal
from uuid import uuid4

Purpose = Literal["stage", "backup", "delete", "rmdir"]


def operation_name(purpose: Purpose) -> str:
    """Keep every leaf at most 48 ASCII units, independently of user names."""
    return f".aws-tui-{purpose}-{uuid4().hex}"


def is_operation_name(name: str, purpose: Purpose) -> bool:
    """Tell whether ``name`` is a leaf that ``operation_name(purpose)`` makes."""
    return re.fullmatch(rf"\.aws-tui-{purpose}-[0-9a-f]{{32}}", name) is not None
