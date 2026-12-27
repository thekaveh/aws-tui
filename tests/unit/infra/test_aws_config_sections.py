"""AWS config section names are parsed exactly as botocore parses them."""

from __future__ import annotations

import pytest
from botocore.configloader import build_profile_map

from aws_tui.infra.aws_config_sections import config_profile_name, config_section_name

HEADERS = (
    "default",
    "profile dev",
    'profile "dev team"',
    "profile 'dev team'",
    "profile   spaced  ",
    "profile\ttabbed",
    "profile a b",
    "profile x # note",
    "profile 'unterminated",
    "profile",
    "profile default",
    "profiledev other",
    "preview",
    "sso-session corp",
    'sso-session "corp sso"',
    "sso-session a b",
    "services shared",
)


@pytest.mark.parametrize("header", HEADERS)
def test_profile_names_match_botocore(header: str) -> None:
    expected = next(iter(build_profile_map({header: {}})["profiles"]), None)
    assert config_profile_name(header) == expected


@pytest.mark.parametrize("header", HEADERS)
def test_sso_session_names_match_botocore(header: str) -> None:
    expected = next(iter(build_profile_map({header: {}})["sso_sessions"]), None)
    assert config_section_name(header, "sso-session") == expected
