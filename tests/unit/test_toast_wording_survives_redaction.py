"""App-written toast text reaches the user as it was written.

Every toast message and action goes through ``redact_text``, the rule that
also cleans logs and crash dumps. That rule reads the word after "credentials",
"secret", "token" or "password" as a secret value, so the app's own wording was
shown as "credentials [REDACTED] the command palette" or "SSO token [REDACTED]".
App wording ends on such a word or puts "," or ";" after it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from aws_tui import app as app_module
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    PermissionDeniedError,
    ProviderUnreachableError,
)
from aws_tui.infra.aws_session import TokenState
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.redaction import redact_text
from aws_tui.vm.chrome.toast_vm import ToastModel
from aws_tui.vm.credential_recovery import classify_recovery_failure
from aws_tui.vm.file_manager.pane_vm import PaneState


class _StubStack:
    """Keeps every raised toast, so the real notification path formats the text."""

    def __init__(self) -> None:
        self.raised: list[ToastModel] = []

    def raise_toast(self, model: ToastModel) -> Any:
        self.raised.append(model)
        return object()


def _assert_shown_as_written(stack: _StubStack) -> None:
    assert stack.raised, "no toast was raised"
    for model in stack.raised:
        assert "REDACTED" not in model.text, model.text


def _app(stack: _StubStack, **ctx_fields: Any) -> Any:
    app: Any = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(
        root_vm=SimpleNamespace(chrome=SimpleNamespace(toast_stack=stack)), **ctx_fields
    )
    return app


_AWS = Connection(name="dev", kind="aws", region="us-east-1", source="config", profile="dev")
_AWS_NO_PROFILE = Connection(name="dev", kind="aws", region="us-east-1", source="config")
_S3_COMPATIBLE = Connection(
    name="minio-local",
    kind="s3-compatible",
    region="us-east-1",
    source="config",
    endpoint_url="https://objects.example.test",
)


@pytest.mark.parametrize("connection", [_AWS, _AWS_NO_PROFILE, _S3_COMPATIBLE])
@pytest.mark.parametrize(
    "signal",
    [
        {"error": PermissionDeniedError("denied")},
        {"error": ProviderUnreachableError("down")},
        {"token_state": TokenState.EXPIRED},
        {"token_state": TokenState.MISSING},
        {"error": AuthRequiredError("auth")},
        {"error": RuntimeError("other")},
    ],
)
def test_every_recovery_guidance_message_survives_redaction(
    connection: Connection, signal: dict[str, Any]
) -> None:
    guidance = classify_recovery_failure(
        connection, retry=app_module._RETRY_CREDENTIALS_HINT, **signal
    )

    assert redact_text(guidance.message) == guidance.message


def test_the_retry_hint_survives_redaction() -> None:
    hint = app_module._RETRY_CREDENTIALS_HINT

    assert redact_text(hint) == hint


@pytest.mark.parametrize("untried", [0, 2])
def test_the_local_fallback_toast_is_shown_as_written(untried: int) -> None:
    stack = _StubStack()

    _app(stack)._raise_local_fallback_toast(untried)

    _assert_shown_as_written(stack)


@pytest.mark.parametrize(
    "outcome",
    [
        "aws-sso-expired",
        "aws-no-creds",
        "unreachable",
        "auth-required",
        "forbidden",
        "timeout",
        "error",
    ],
)
def test_each_boot_failure_toast_is_shown_as_written(outcome: str) -> None:
    stack = _StubStack()

    _app(stack)._raise_failure_toast(_AWS, outcome, trying_next=True)

    _assert_shown_as_written(stack)


def test_the_config_risk_toasts_are_shown_as_written() -> None:
    entry = SimpleNamespace(
        name="minio-local", kind="s3-compatible", credentials="static", verify_tls=False
    )
    config = SimpleNamespace(connections={"minio-local": entry})
    stack = _StubStack()
    app = _app(stack, config_store=SimpleNamespace(load=lambda: config))

    app_module._raise_config_risk_toasts(app._app_ctx)

    assert [model.id for model in stack.raised] == [
        "config-static-credentials",
        "config-verify-tls-disabled",
    ]
    _assert_shown_as_written(stack)


def test_the_generic_recovery_toast_is_shown_as_written() -> None:
    stack = _StubStack()

    _app(stack)._show_generic_credential_guidance(_AWS)

    _assert_shown_as_written(stack)


def test_the_retry_not_applied_toast_is_shown_as_written() -> None:
    stack = _StubStack()
    app = _app(stack)
    app._source_revision = 0

    app._announce_retry_not_applied(0)

    _assert_shown_as_written(stack)


@pytest.mark.asyncio
async def test_the_recovery_success_toast_is_shown_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_module, "connection_binding_identity", lambda _c: "same")
    stack = _StubStack()
    app: Any = object.__new__(app_module.AwsTuiApp)
    app._source_revision = 0
    app._app_ctx = SimpleNamespace(
        root_vm=SimpleNamespace(
            active_connection=_AWS,
            content_host=SimpleNamespace(current_id="s3", current=object()),
            chrome=SimpleNamespace(toast_stack=stack),
            refresh_connection_state=lambda *_args: None,
        ),
        connection_resolver=SimpleNamespace(resolve=lambda _name: _AWS),
        aws_session=SimpleNamespace(
            probe_token=lambda _c: SimpleNamespace(state=TokenState.CONNECTED)
        ),
        log_sink=SimpleNamespace(warning=lambda *_a, **_k: None, error=lambda *_a, **_k: None),
    )
    app.service_navigation = SimpleNamespace(owner=None, clear_local_fallback=lambda: None)

    async def refreshed(**_kwargs: Any) -> PaneState:
        return PaneState.IDLE

    app._refresh_source_for_credential_recovery = refreshed
    app._credential_recovery_is_current = lambda **_kwargs: True
    app._clear_connection_unreachable = lambda *_args: None

    await app._recover_active_source()

    assert [model.id for model in stack.raised] == ["credential-recovery-success"]
    _assert_shown_as_written(stack)
