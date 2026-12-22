"""Shared fixtures for E2E journeys."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from aws_tui.composition import AppContext, build_app_context
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.infra.connection_resolver import Connection
from aws_tui.services.s3.service import S3Service


@pytest.fixture
def app_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[AppContext]:
    """Build a fresh ``AppContext`` rooted at tmp dirs (no home pollution)."""
    stdlib_logger = logging.getLogger("aws_tui")
    logger_baseline = (stdlib_logger.level, stdlib_logger.propagate)
    cfg = tmp_path / "config"
    cache = tmp_path / "cache"
    cfg.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    ctx = build_app_context(config_dir=cfg, cache_dir=cache)
    connection = Connection(
        name="e2e-default",
        kind="aws",
        region="us-east-1",
        source="config",
        profile="e2e-default",
    )
    monkeypatch.setattr(ctx.connection_resolver, "list", lambda **_: [connection])
    s3_service = ctx.registry.get("s3")
    assert isinstance(s3_service, S3Service)
    monkeypatch.setattr(s3_service, "_s3_fs_factory", lambda _connection: InMemoryFS())
    try:
        yield ctx
    finally:
        # Best-effort dispose.
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()
        assert (stdlib_logger.level, stdlib_logger.propagate) == logger_baseline
        assert all(
            getattr(handler, "baseFilename", None) != str(ctx.log_sink.path)
            for handler in stdlib_logger.handlers
        )
