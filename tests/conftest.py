"""Top-level pytest fixtures shared by every tier.

Tier-specific fixtures live in ``tests/<tier>/conftest.py``.
"""

from __future__ import annotations

import itertools
import os
from pathlib import Path

import pytest

from tests.helpers import HOST_APP_ENVIRONMENT_VARIABLES, host_aws_environment

# Before anything imports ``aws_tui``: importing the package imports the transfers overlay, which
# reads its linger once. So this module imports ``aws_tui`` modules only inside fixtures.
for _variable in HOST_APP_ENVIRONMENT_VARIABLES:
    os.environ.pop(_variable, None)

_TESTS_ROOT = Path(__file__).parent

# Tiers that start the whole app. Their tests write ``tmp_path / "aws-config"``
# (and the credentials file) and expect the app to read it through the
# ``AWS_CONFIG_FILE`` / ``AWS_SHARED_CREDENTIALS_FILE`` variables.
_TIERS_WITH_PRIVATE_AWS_FILES = frozenset({"integration", "e2e"})

_USER_FOLDERS = itertools.count()


@pytest.fixture
def _isolated_user_folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A per-test folder in the pytest temporary base, created only if a test writes there."""
    return tmp_path_factory.getbasetemp() / "user-folders" / str(next(_USER_FOLDERS))


@pytest.fixture(autouse=True)
def _isolated_user_folders(monkeypatch: pytest.MonkeyPatch, _isolated_user_folder: Path) -> None:
    """Keep every test away from the developer's aws-tui config and cache folders.

    A test that builds an app context, a theme store or a config store without
    explicit paths would otherwise read the real ``config.toml`` and themes.
    ``config_home()`` and ``cache_home()`` resolve to absent folders here, and
    ``Path.home()`` does too, so the legacy ``~/.config/aws-tui`` and the
    ``~/.aws`` defaults are absent as well. A test that sets its own location,
    by patching ``Path.home`` or the ``paths`` resolvers, patches after this
    fixture and wins.
    """
    from aws_tui.infra import paths

    home = _isolated_user_folder / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(
        paths, "user_config_dir", lambda *args, **kwargs: str(_isolated_user_folder / "config")
    )
    monkeypatch.setattr(
        paths, "user_cache_dir", lambda *args, **kwargs: str(_isolated_user_folder / "cache")
    )


@pytest.fixture(autouse=True)
def _isolated_aws_environment(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_user_folder: Path,
) -> None:
    """Keep every test independent of the developer's AWS environment.

    Every tier runs without the host's credential, profile, region, endpoint,
    retry and CA bundle variables, so a fallback such as the ``us-east-1``
    default region does not change with ``AWS_DEFAULT_REGION`` on the machine
    that runs the suite, and boto never asks the EC2 metadata service for
    credentials. The host's ``AWS_TUI_DEMO`` and ``AWS_TUI_TRANSFER_LINGER`` are
    removed too, so no launch starts in demo mode unless the test asks for it.

    The AWS config, credentials and boto files are never the host's. The
    integration and e2e tiers get empty files in ``tmp_path``. Other tiers get
    absent files outside ``tmp_path``, so no extra files show up in their
    directory listings; a test that needs one sets the variable itself.
    """
    for variable in (*host_aws_environment(os.environ), *HOST_APP_ENVIRONMENT_VARIABLES):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    aws_files = (
        ("AWS_CONFIG_FILE", "aws-config"),
        ("AWS_SHARED_CREDENTIALS_FILE", "aws-credentials"),
        ("BOTO_CONFIG", "boto-config"),
    )
    tier = request.path.relative_to(_TESTS_ROOT).parts[0]
    if tier not in _TIERS_WITH_PRIVATE_AWS_FILES:
        for variable, filename in aws_files:
            monkeypatch.setenv(variable, str(_isolated_user_folder / filename))
        return
    tmp_path: Path = request.getfixturevalue("tmp_path")
    for variable, filename in aws_files:
        path = tmp_path / filename
        path.write_text("", encoding="utf-8")
        monkeypatch.setenv(variable, str(path))


@pytest.fixture(autouse=True)
def _isolated_user_theme_files(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep themes independent of the developer's own theme files.

    A ``ThemeStore()`` with default paths prefers a theme file in the user's
    config folder and appends its ``theme.tcss`` overlay. Snapshot, theme and
    whole-app tests build it that way, so a local ``themes/carbon.tcss`` changed
    their CSS. The folder named here does not exist, so only built-in themes
    load. Tests of user themes pass explicit paths.
    """
    from aws_tui.infra import theme_store

    absent = tmp_path_factory.getbasetemp() / "no-user-config"
    monkeypatch.setattr(theme_store, "_default_user_themes_dir", lambda: absent / "themes")
    monkeypatch.setattr(theme_store, "_default_user_overlay", lambda: absent / "theme.tcss")
