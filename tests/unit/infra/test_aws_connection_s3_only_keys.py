"""An aws connection that sets an S3-compatible-only key still loads, and the key is logged by name."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from aws_tui.infra.config_store import ConfigStore, ConnectionEntry, _validate_connection_entry
from aws_tui.infra.redaction import redact_text

LOGGER = "aws_tui.infra.config_store"

# Each value carries a sentinel, so a leak of the value into the warning is visible.
S3_ONLY_LINES = (
    ("endpoint_url", '"https://ENDPOINT-SENTINEL.example.test"'),
    ("credentials", '"keychain:CREDREF-SENTINEL"'),
    ("access_key_id", '"AKID-SENTINEL"'),
    ("secret_access_key", '"SECRET-SENTINEL"'),
    ("session_token", '"TOKEN-SENTINEL"'),
    ("force_path_style", "true"),
    ("verify_tls", "false"),
)
SENTINELS = (
    "ENDPOINT-SENTINEL",
    "CREDREF-SENTINEL",
    "AKID-SENTINEL",
    "SECRET-SENTINEL",
    "TOKEN-SENTINEL",
)


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.toml"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and record.levelno == logging.WARNING
    ]


def _ignored_keys(message: str) -> list[str]:
    listed = message.split("keys: ", maxsplit=1)[1].split(";", maxsplit=1)[0]
    return listed.split(", ")


@pytest.mark.parametrize(("key", "value"), S3_ONLY_LINES)
def test_an_aws_connection_that_sets_an_s3_only_key_warns_by_name(
    config_path: Path, caplog: pytest.LogCaptureFixture, key: str, value: str
) -> None:
    config_path.write_text(
        f'[connections.local]\nkind = "aws"\nprofile = "local"\n{key} = {value}\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        config = ConfigStore(path=config_path).load()

    assert config.connections["local"].kind == "aws"
    (message,) = _warnings(caplog)
    assert "'local'" in message
    assert _ignored_keys(message) == [key]
    assert redact_text(message) == message
    for sentinel in SENTINELS:
        assert sentinel not in message


def test_an_aws_connection_with_only_its_own_keys_does_not_warn(
    config_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_path.write_text(
        '[connections.local]\nkind = "aws"\nprofile = "local"\nregion = "us-east-1"\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ConfigStore(path=config_path).load()

    assert _warnings(caplog) == []


def test_a_written_default_is_still_named_because_the_raw_table_is_read(
    config_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The parsed entry holds verify_tls=True and force_path_style=False either way,
    # so only the file tells a written default from an absent key.
    config_path.write_text(
        '[connections.local]\nkind = "aws"\nprofile = "local"\n'
        "verify_tls = true\nforce_path_style = false\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ConfigStore(path=config_path).load()

    (message,) = _warnings(caplog)
    assert _ignored_keys(message) == ["force_path_style", "verify_tls"]


def test_one_aws_connection_gets_one_warning_for_all_of_its_keys(
    config_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_path.write_text(
        '[connections.local]\nkind = "aws"\nprofile = "local"\n'
        'endpoint_url = "https://ENDPOINT-SENTINEL.example.test"\n'
        'access_key_id = "AKID-SENTINEL"\n'
        'secret_access_key = "SECRET-SENTINEL"\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ConfigStore(path=config_path).load()

    (message,) = _warnings(caplog)
    assert _ignored_keys(message) == ["access_key_id", "endpoint_url", "secret_access_key"]
    assert redact_text(message) == message


def test_an_entry_built_in_code_is_checked_by_its_values(caplog: pytest.LogCaptureFixture) -> None:
    entry = ConnectionEntry(
        name="local",
        kind="aws",
        profile="local",
        endpoint_url="https://ENDPOINT-SENTINEL.example.test",
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _validate_connection_entry(entry)

    (message,) = _warnings(caplog)
    assert _ignored_keys(message) == ["endpoint_url"]
    assert "ENDPOINT-SENTINEL" not in message


def test_a_plain_aws_entry_and_an_s3_compatible_entry_do_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    plain = ConnectionEntry(name="dev", kind="aws", profile="dev", region="us-east-1")
    s3 = ConnectionEntry(
        name="minio",
        kind="s3-compatible",
        endpoint_url="http://localhost:9000",
        credentials="static",
        access_key_id="AKID-SENTINEL",
        secret_access_key="SECRET-SENTINEL",
        region="us-east-1",
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _validate_connection_entry(plain)
        _validate_connection_entry(s3)

    assert _warnings(caplog) == []
