"""Unit tests never read the developer's aws-tui folders or AWS files."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aws_tui.infra import paths
from aws_tui.infra.config_store import ConfigStore
from aws_tui.infra.connection_resolver import ConnectionResolver
from aws_tui.infra.theme_store import ThemeStore


def test_unit_tests_use_isolated_user_folders_and_aws_files(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    base = tmp_path_factory.getbasetemp()

    for folder in (paths.config_home(), paths.cache_home(), Path.home()):
        assert folder.is_relative_to(base), folder
        assert not folder.exists(), folder
    for variable in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG"):
        configured = Path(os.environ[variable])
        assert configured.is_relative_to(base), variable
        assert not configured.exists(), variable
    # Stores built without explicit paths read only those absent locations.
    assert ConfigStore().path.is_relative_to(base)
    assert ThemeStore().list_themes() == list(ThemeStore.BUILTIN_NAMES)
    assert ConnectionResolver(config_store=ConfigStore()).list(metadata_only=True) == []
