from __future__ import annotations

import os
from pathlib import Path

from tests.helpers import host_aws_environment


def test_integration_tests_use_isolated_aws_files(tmp_path: Path) -> None:
    for variable in (
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "BOTO_CONFIG",
    ):
        configured = Path(os.environ[variable])
        assert configured.parent == tmp_path
        assert configured.read_text(encoding="utf-8") == ""

    assert os.environ["AWS_EC2_METADATA_DISABLED"] == "true"
    assert host_aws_environment(os.environ) == set()


def test_the_isolation_names_the_ca_bundle_endpoint_and_retry_variables() -> None:
    # The fixture and the guard above share host_aws_environment, so pin its names here.
    host = {
        "AWS_CA_BUNDLE": "placeholder",
        "REQUESTS_CA_BUNDLE": "placeholder",
        "AWS_ENDPOINT_URL": "placeholder",
        "AWS_ENDPOINT_URL_S3": "placeholder",
        "AWS_ENDPOINT_URL_ATHENA": "placeholder",
        "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "placeholder",
        "AWS_USE_FIPS_ENDPOINT": "placeholder",
        "AWS_USE_DUALSTACK_ENDPOINT": "placeholder",
        "AWS_MAX_ATTEMPTS": "placeholder",
        "AWS_RETRY_MODE": "placeholder",
        "AWS_PROFILE": "placeholder",
    }
    unrelated = {"HOME": "placeholder", "AWS_TUI_DEMO": "placeholder"}
    assert host_aws_environment(host | unrelated) == set(host)


def test_tests_run_without_the_host_app_variables() -> None:
    """``AWS_TUI_DEMO=1`` in the shell put every CLI test in demo mode.

    ``AWS_TUI_TRANSFER_LINGER`` is read once, when the transfers overlay is imported, so a host
    value changed how long finished rows stayed in every test of the overlay.
    """
    from aws_tui.ui.widgets import transfers_overlay

    assert {"AWS_TUI_DEMO", "AWS_TUI_TRANSFER_LINGER"} & set(os.environ) == set()
    assert transfers_overlay._LINGER_SECONDS == transfers_overlay._DEFAULT_LINGER_SECONDS
