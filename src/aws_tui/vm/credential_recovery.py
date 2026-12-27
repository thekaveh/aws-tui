"""Pure, secret-safe guidance for active-source credential recovery."""

from __future__ import annotations

import hashlib
import json
import shlex
from dataclasses import dataclass
from enum import StrEnum

from aws_tui.domain.filesystem import (
    AuthRequiredError,
    PermissionDeniedError,
    ProviderUnreachableError,
)
from aws_tui.domain.s3_fs import endpoint_without_userinfo
from aws_tui.domain.transfer_history import TransferConnectionIdentity
from aws_tui.infra.aws_session import TokenState
from aws_tui.infra.connection_resolver import Connection

ConnectionBindingIdentity = tuple[
    str,
    str,
    str,
    str,
    str | None,
    str | None,
    bool,
    bool,
]


class RecoveryFailureKind(StrEnum):
    """Stable user-facing credential recovery failure categories."""

    SSO_EXPIRED = "sso_expired"
    CREDENTIALS_MISSING = "credentials_missing"
    ACCESS_DENIED = "access_denied"
    NETWORK = "network"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class RecoveryGuidance:
    """Fixed guidance safe to display without exposing provider details."""

    kind: RecoveryFailureKind
    message: str
    retryable: bool


def connection_binding_identity(connection: Connection) -> ConnectionBindingIdentity:
    """Return the stable, non-secret routing identity of one connection.

    Credential values are deliberately excluded because recovery is expected
    to pick up rotated credentials. Profile, endpoint and transport choices
    remain part of the identity because changing any of them can redirect the
    retry to a different account or server while retaining the same display
    name and region.
    """
    return (
        connection.kind,
        connection.name,
        connection.region,
        connection.source,
        connection.profile,
        endpoint_without_userinfo(connection.endpoint_url),
        connection.force_path_style,
        connection.verify_tls,
    )


def classify_recovery_failure(
    connection: Connection,
    *,
    token_state: TokenState | None = None,
    error: BaseException | None = None,
    retry: str = "press a to retry",
) -> RecoveryGuidance:
    """Classify typed recovery signals without interpolating error details.

    ``retry`` is the instruction that ends each message. The caller supplies it,
    because the key depends on the keymap and on the page: on EMR Serverless, ``a``
    opens the application picker.

    Toasts redact each message, and that rule reads the word after "credentials" as a
    secret. Each such word therefore ends the message or has "," or ";" after it.
    """
    if isinstance(error, PermissionDeniedError):
        return RecoveryGuidance(
            kind=RecoveryFailureKind.ACCESS_DENIED,
            message=(
                "This identity is signed in, but it does not have permission "
                "to read the active source. Update IAM or resource permissions, "
                f"then {retry}."
            ),
            retryable=True,
        )
    if isinstance(error, ProviderUnreachableError):
        return RecoveryGuidance(
            kind=RecoveryFailureKind.NETWORK,
            message=(
                "The active source could not be reached. Check network, VPN, DNS, "
                f"TLS, and the configured endpoint, then {retry}."
            ),
            retryable=True,
        )
    if token_state is TokenState.EXPIRED:
        profile = shlex.quote(connection.profile or connection.name)
        return RecoveryGuidance(
            kind=RecoveryFailureKind.SSO_EXPIRED,
            message=(
                "AWS SSO session expired. Run `aws sso login --profile "
                f"{profile}` externally, then {retry}."
            ),
            retryable=True,
        )
    if token_state is TokenState.MISSING or isinstance(error, AuthRequiredError):
        if connection.kind == "s3-compatible":
            return RecoveryGuidance(
                kind=RecoveryFailureKind.CREDENTIALS_MISSING,
                message=(
                    "aws-tui could not read the S3-compatible credentials; repair the "
                    "configured keychain, environment, AWS profile, or static source "
                    f"externally, then {retry}."
                ),
                retryable=True,
            )
        # A config connection without a profile uses the default credential chain, so the
        # command names no profile; naming the connection would point at a profile that may not exist.
        command = "aws sts get-caller-identity"
        if connection.profile:
            command += f" --profile {shlex.quote(connection.profile)}"
        return RecoveryGuidance(
            kind=RecoveryFailureKind.CREDENTIALS_MISSING,
            message=(
                "aws-tui could not find AWS credentials; configure shared credentials, "
                "credential_process, environment or role credentials; verify with "
                f"`{command}`; then {retry}."
            ),
            retryable=True,
        )
    return RecoveryGuidance(
        kind=RecoveryFailureKind.OTHER,
        message=(
            "Recovery could not verify the active source. Check the "
            f"source configuration and logs, then {retry}."
        ),
        retryable=True,
    )


__all__ = [
    "ConnectionBindingIdentity",
    "RecoveryFailureKind",
    "RecoveryGuidance",
    "classify_recovery_failure",
    "connection_binding_identity",
    "connection_history_identity",
]


def connection_history_identity(
    connection: Connection | None, provider: object
) -> TransferConnectionIdentity:
    """Hash the original routing and provider namespace without storing secrets."""
    namespace = getattr(provider, "storage_identity", None)
    if namespace is None:
        if connection is None:
            raise ValueError("transfer local namespace is unavailable")
        namespace = ("namespace_unavailable",)
    routing = connection_binding_identity(connection) if connection is not None else ("local",)
    fingerprint = hashlib.sha256(
        json.dumps((routing, namespace), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return TransferConnectionIdentity(
        kind=connection.kind if connection is not None else "local",
        name=connection.name if connection is not None else "",
        fingerprint=fingerprint,
    )
