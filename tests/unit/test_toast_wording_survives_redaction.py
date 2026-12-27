"""App-written text reaches the user as it was written.

Toast messages and actions, pane and dialog errors, and doctor output all go
through ``redact_text``, the rule that also cleans logs and crash dumps. That
rule reads the word after "credentials", "secret", "token" or "password" as a
secret value, so the app's own wording was shown as "credentials [REDACTED] the
command palette" or "SSO token [REDACTED]". App wording ends on such a word or
puts "," or ";" after it.

The static scan at the end is the backstop for the modules listed in
``_SCANNED_MODULES``: every string literal in them comes back from
``redact_text`` with its words unchanged. The list holds modules whose own
wording reaches ``redact_text``; it is not every module that writes text a
user can see.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import CredentialRetrievalError, NoCredentialsError
from vmx import NULL_DISPATCHER

import aws_tui
from aws_tui import app as app_module
from aws_tui.domain import athena, emr_serverless, glue, overview_client, s3_fs
from aws_tui.domain.aws_auth import AWS_AUTH_ERROR_CODES
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    FileEntry,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    ProviderError,
    ProviderUnreachableError,
    ThrottledError,
    ValidationError,
)
from aws_tui.infra import doctor
from aws_tui.infra.aws_session import TokenState
from aws_tui.infra.config_store import ConfigError, ConnectionEntry, _validate_connection_entry
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.doctor import DoctorPaths, collect_local_diagnostics
from aws_tui.infra.redaction import redact_text
from aws_tui.services.s3.service import _aioboto3_session_for
from aws_tui.ui import notifications
from aws_tui.vm._errors import visible_error_text
from aws_tui.vm.chrome.toast_vm import ToastModel
from aws_tui.vm.credential_recovery import classify_recovery_failure
from aws_tui.vm.emr_serverless.page_vm import EmrServerlessPageVM
from aws_tui.vm.file_manager import pane_vm
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.settings.s3_connections_vm import S3ConnectionsVM
from tests.helpers import new_hub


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


def test_the_retry_local_fallback_toast_names_the_source_as_written() -> None:
    stack = _StubStack()

    _app(stack)._raise_local_fallback_toast(source=_S3_COMPATIBLE)

    _assert_shown_as_written(stack)
    assert "minio-local unavailable, both panes set to local" in stack.raised[0].text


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


def _shutdown_steps_with_notice() -> list[str]:
    """The constant step id of every ``await_cleanup`` call in app.py."""
    tree = ast.parse(_source_path("app.py").read_text(encoding="utf-8"))
    steps: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "await_cleanup"
            and node.args
        ):
            pieces = _literal_pieces(node.args[0])
            if pieces is not None:
                steps.append(_FIELD.join(pieces))
    return steps


def test_every_shutdown_step_notice_is_shown_as_written() -> None:
    """The step "credential_recovery.task" was shown as "Still saving credential [REDACTED]…"."""
    steps = _shutdown_steps_with_notice()

    assert "credential_recovery.task" in steps
    generic = app_module._shutdown_step_notice("unknown.step")
    for step in steps:
        assert app_module._shutdown_step_notice(step) != generic, step
        stack = _StubStack()
        notifications.advise(
            stack,  # type: ignore[arg-type]
            subject="Transfer",
            message=app_module._shutdown_step_notice(step),
        )
        _assert_shown_as_written(stack)


def test_the_credential_retry_shutdown_notice_says_it_is_stopping() -> None:
    """Quit cancels the retry; the notice said it was still saving it."""
    assert app_module._shutdown_step_notice("credential_recovery.task") == (
        "Still stopping the sign-in retry…"
    )


@pytest.mark.parametrize(
    "error",
    [
        PermissionDeniedError("denied"),
        NotFoundError("missing"),
        ThrottledError("throttled"),
        ProviderUnreachableError("down"),
        AuthRequiredError("auth"),
        ValidationError("invalid"),
        RuntimeError("other"),
    ],
)
def test_each_emr_cancel_failure_toast_is_shown_as_written(error: Exception) -> None:
    result = EmrServerlessPageVM._cancel_error_result(error)
    assert result.message
    stack = _StubStack()

    notifications.advise(stack, subject="Job", message=result.message)  # type: ignore[arg-type]

    _assert_shown_as_written(stack)


def _assert_doctor_shows_as_written(check: doctor.DoctorCheck) -> None:
    assert check._public()["next_step"] == check.next_step


@pytest.mark.parametrize(
    "result",
    ["ok", "missing_credentials", "expired_sso", "unreadable_sso", "invalid_config", "unverified"],
)
def test_each_doctor_authentication_step_is_shown_as_written(result: str) -> None:
    _assert_doctor_shows_as_written(doctor._auth_check(result, {}))


@pytest.fixture
def offline_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DoctorPaths:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))
    for key in tuple(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("BOTO_CONFIG", str(home / "absent-boto-config"))
    paths = DoctorPaths(
        home / "config.toml",
        home / "cache",
        home / "aws-config",
        home / "aws-credentials",
        home / "sso",
    )
    paths.sso_cache_dir.mkdir()
    return paths


def test_every_doctor_step_without_sources_is_shown_as_written(offline_paths: DoctorPaths) -> None:
    report = collect_local_diagnostics(offline_paths)

    assert {check.name for check in report.checks} >= {"sources", "offline"}
    for check in report.checks:
        _assert_doctor_shows_as_written(check)


def test_the_doctor_step_for_an_unparsable_config_is_shown_as_written(
    offline_paths: DoctorPaths,
) -> None:
    offline_paths.config_file.write_text("[connections.broken\n", encoding="utf-8")

    report = collect_local_diagnostics(offline_paths)

    config = next(check for check in report.checks if check.name == "config")
    assert config.result == "invalid_config"
    for check in report.checks:
        _assert_doctor_shows_as_written(check)


def _probe_next_steps() -> list[str]:
    """The constant next step of every ``_check`` and ``_ProbeStop`` in doctor_probe.py."""
    tree = ast.parse(_source_path("infra/doctor_probe.py").read_text(encoding="utf-8"))
    steps: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        position = {"_check": 2, "_ProbeStop": 1}.get(node.func.id)
        if position is None or len(node.args) <= position:
            continue
        argument = node.args[position]
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            steps.append(argument.value)
    return steps


def test_every_doctor_probe_step_is_shown_as_written() -> None:
    steps = _probe_next_steps()

    assert len(steps) >= 10, steps
    for step in steps:
        assert doctor._display(step) == step


def _credential_process_failure() -> CredentialRetrievalError:
    return CredentialRetrievalError(provider="process", error_msg="synthetic process output")


def _assert_error_shown_as_written(error: BaseException | None) -> None:
    assert error is not None
    assert visible_error_text(error) == str(error)


class _FailedListing:
    """A file system whose every listing fails with one error."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise self._error


@pytest.mark.asyncio
async def test_the_file_pane_shows_errors_through_the_checked_helper() -> None:
    """The S3 checks below hold for the file pane only if it uses this helper.

    Before, the pane kept a private copy, so a change to that copy escaped them.
    The name check alone misses a pane that calls another function, so the pane
    also shows a real S3 error here.
    """
    assert pane_vm.visible_error_text is visible_error_text

    error = s3_fs._auth_error(NoCredentialsError())
    pane = pane_vm.PaneVM(
        provider=_FailedListing(error),  # type: ignore[arg-type]
        hub=new_hub(),
        dispatcher=NULL_DISPATCHER,
    )
    pane.construct()
    await pane.setup()
    try:
        assert pane.state is PaneState.AUTH_REQUIRED
        assert pane.viewmodel.error_text == str(error)
    finally:
        pane.dispose()


@pytest.mark.parametrize(
    "error", [_credential_process_failure(), NoCredentialsError()], ids=["process", "none"]
)
def test_the_s3_authentication_error_is_shown_as_written(error: BaseException) -> None:
    mapped = s3_fs._auth_error(error)

    _assert_error_shown_as_written(mapped)
    assert str(mapped).endswith(s3_fs._AUTH_HINT)


def test_the_s3_rename_cleanup_error_is_shown_as_written() -> None:
    message = s3_fs._manual_cleanup_message("destination", s3_fs._COPY_RESPONSE_WITHOUT_ETAG)

    _assert_error_shown_as_written(ProviderError(message))


def test_the_s3_compatible_missing_keys_error_is_shown_as_written() -> None:
    connection = Connection(
        name="minio-local",
        kind="s3-compatible",
        region="us-east-1",
        source="explicit",
        endpoint_url="http://localhost:9000",
    )

    with pytest.raises(AuthRequiredError) as raised:
        _aioboto3_session_for(connection)

    _assert_error_shown_as_written(raised.value)


def test_the_glue_missing_credentials_error_is_shown_as_written() -> None:
    _assert_error_shown_as_written(glue.map_glue_error(NoCredentialsError()))


@pytest.mark.parametrize("code", sorted(AWS_AUTH_ERROR_CODES))
def test_each_glue_authentication_message_is_shown_as_written(code: str) -> None:
    message = glue._glue_error_message(code)

    assert redact_text(message) == message


def test_the_emr_credential_process_error_is_shown_as_written() -> None:
    _assert_error_shown_as_written(emr_serverless._map_boto_error(_credential_process_failure()))


def test_the_athena_credential_process_error_is_shown_as_written() -> None:
    _assert_error_shown_as_written(athena.map_athena_error(_credential_process_failure()))


@pytest.mark.parametrize(
    "error",
    [
        AuthRequiredError("raw"),
        PermissionDeniedError("raw"),
        ThrottledError("raw"),
        NotFoundError("raw"),
        ProviderUnreachableError("raw"),
        ValidationError("raw"),
        ProviderError("raw"),
    ],
)
def test_each_overview_error_summary_is_shown_as_written(error: ProviderError) -> None:
    _assert_error_shown_as_written(overview_client._safe_error(error))


@pytest.mark.parametrize(
    "credentials",
    ["static", "unsupported:reference"],
)
def test_each_connection_credentials_error_is_shown_as_written(credentials: str) -> None:
    entry = ConnectionEntry(
        name="minio-local",
        kind="s3-compatible",
        endpoint_url="https://objects.example.test",
        credentials=credentials,
    )

    with pytest.raises(ConfigError) as raised:
        _validate_connection_entry(entry)

    assert redact_text(str(raised.value)) == str(raised.value)


def test_the_shared_keychain_entry_error_is_shown_as_written() -> None:
    vm: Any = SimpleNamespace(
        _writes_keychain=lambda _entry: True, _service_is_still_referenced=lambda _service: True
    )

    with pytest.raises(ConfigError) as raised:
        S3ConnectionsVM._ensure_credential_service_available(vm, object(), "aws-tui:minio-local")

    assert redact_text(str(raised.value)) == str(raised.value)


# Modules whose own wording reaches ``redact_text`` (toasts, pane and dialog errors, doctor).
# Other modules also write text a user can see; add a module here when its text gets redacted.
_SCANNED_MODULES = (
    "app.py",
    "vm/credential_recovery.py",
    "vm/emr_serverless/page_vm.py",
    "infra/doctor.py",
    "infra/doctor_probe.py",
    "domain/s3_fs.py",
    "domain/emr_serverless.py",
    "domain/athena.py",
    "domain/glue.py",
    "domain/overview_client.py",
    "infra/config_store.py",
    "vm/settings/s3_connections_vm.py",
    "services/s3/service.py",
    "infra/keymap_store.py",
    "infra/aws_session.py",
    "domain/athena_runner.py",
    "domain/local_fs.py",
    "domain/cross_fs.py",
    "domain/s3_versions.py",
    "domain/emr_cloudwatch_logs.py",
    "ui/widgets/settings/s3_connections_panel.py",
)
_FIELD = "VALUE"


def _source_path(relative: str) -> Path:
    return Path(aws_tui.__file__).parent / relative


def _docstrings(tree: ast.Module) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr):
            found.add(id(node.body[0].value))
    return found


def _literal_pieces(node: ast.AST) -> list[str] | None:
    """The literal text of a string or f-string, split where an f-string inserts a value."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if not isinstance(node, ast.JoinedStr):
        return None
    pieces = [""]
    for value in node.values:
        if isinstance(value, ast.Constant):
            pieces[-1] += str(value.value)
        else:
            pieces.append("")
    return pieces


def _words_changed_by_redaction(relative: str) -> list[str]:
    """Literals whose own words ``redact_text`` changes.

    An f-string's inserted values become a neutral word. Redaction may hide such a value, for
    example ``credentials=...`` in a ``__repr__``, but never the words the code wrote.
    """
    tree = ast.parse(_source_path(relative).read_text(encoding="utf-8"))
    skipped = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            skipped.update(id(value) for value in node.values)
    changed: list[str] = []
    for node in ast.walk(tree):
        pieces = None if id(node) in skipped else _literal_pieces(node)
        if pieces is None:
            continue
        text = _FIELD.join(pieces)
        shown = redact_text(text)
        kept = rf"(?:{_FIELD}|\[REDACTED\])".join(re.escape(piece) for piece in pieces)
        if re.fullmatch(kept, shown, re.DOTALL) is None:
            changed.append(f"{relative}:{getattr(node, 'lineno', '?')}: {text!r} -> {shown!r}")
    return changed


@pytest.mark.parametrize("relative", _SCANNED_MODULES)
def test_no_app_wording_in_the_module_is_changed_by_redaction(relative: str) -> None:
    assert _source_path(relative).is_file()

    assert _words_changed_by_redaction(relative) == []
