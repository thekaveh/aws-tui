"""AWS session factory + SSO cache token probe.

This module is the only place in the infra layer that touches ``aioboto3``
and ``botocore``. It serves two roles:

1. ``probe_token`` performs a cheap, fully-offline freshness check on the
   SSO token cache so the UI can render a connection's auth status
   without doing a network call.
2. ``client`` returns an async context manager for an aioboto3 client,
   pre-configured with retries, timeouts, and the right credentials.

``AwsSession`` does not initiate sign-in, and aws-tui does not orchestrate an
AWS CLI shell-out. Users run ``aws sso login --profile <name>`` themselves;
we only observe the resulting shared configuration and token cache.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any, Final

import aioboto3
import botocore.exceptions
from botocore.config import Config as BotoConfig

from aws_tui.infra.aws_config_sections import config_profile_name
from aws_tui.infra.connection_resolver import Connection, _default_aws_config_path
from aws_tui.version import __version__

_logger = logging.getLogger("aws_tui.infra.aws_session")

#: Seconds of skew tolerated before a token is treated as expired.
_SKEW_BUFFER: Final[timedelta] = timedelta(seconds=60)

# A failure of these ends the cached session, so the next call logs in again. Infra may not
# import ``domain/aws_auth.py`` (``scripts/check-layers.sh``), so these mirror its
# ``AWS_CREDENTIAL_EXCEPTIONS`` and ``AWS_AUTH_ERROR_CODES``. Keep the two lists in step.
_CREDENTIAL_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    botocore.exceptions.NoCredentialsError,
    botocore.exceptions.PartialCredentialsError,
    botocore.exceptions.ProfileNotFound,
    botocore.exceptions.TokenRetrievalError,
    botocore.exceptions.CredentialRetrievalError,
    botocore.exceptions.SSOTokenLoadError,
    botocore.exceptions.UnauthorizedSSOTokenError,
    botocore.exceptions.NoAuthTokenError,
)
_AUTH_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "AuthFailure",
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidAccessKeyId",
        "InvalidClientTokenId",
        "InvalidSignatureException",
        "SignatureDoesNotMatch",
        "TokenRefreshRequired",
        "UnrecognizedClientException",
    }
)


class TokenState(StrEnum):
    CONNECTED = "connected"
    EXPIRED = "expired"
    MISSING = "missing"


@dataclass(frozen=True, slots=True)
class TokenProbeResult:
    state: TokenState
    expires_at: datetime | None = None
    # True when the access token has lapsed but the cached refresh material is still valid, so
    # the live path refreshes it. The probe reports that as connected, without an expiry.
    refreshable: bool = False


class AuthExpiredError(Exception):
    """Raised by callers higher up the stack when a 401-equivalent fires."""


class TokenLoadError(Exception):
    """Raised when the SSO cache file is present but unparseable."""


def _default_sso_cache_dir() -> Path:
    return Path.home() / ".aws" / "sso" / "cache"


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


class AwsSession:
    """boto3 + aioboto3 session factory. Owns aioboto3 client lifecycle."""

    def __init__(
        self,
        *,
        sso_cache_dir: Path | None = None,
        aws_config_path: Path | None = None,
    ) -> None:
        self._sso_cache_dir: Path = (
            sso_cache_dir if sso_cache_dir is not None else _default_sso_cache_dir()
        )
        self._aws_config_path: Path = (
            aws_config_path if aws_config_path is not None else _default_aws_config_path()
        )
        # Open client context managers we still need to __aexit__ on shutdown.
        self._open_clients: list[AbstractAsyncContextManager[Any]] = []
        # One aioboto3 session per credential route, so botocore's credential cache is reused.
        self._sessions: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Token probe
    # ------------------------------------------------------------------

    def probe_token(self, connection: Connection) -> TokenProbeResult:
        """Cheap freshness check on the local SSO cache. No network calls.

        For ``s3-compatible`` connections (no SSO involved) the result is
        purely a function of whether ``access_key_id`` and
        ``secret_access_key`` are populated on the connection.
        """
        if connection.kind == "s3-compatible":
            if connection.access_key_id and connection.secret_access_key:
                return TokenProbeResult(state=TokenState.CONNECTED)
            return TokenProbeResult(state=TokenState.MISSING)

        if connection.kind != "aws":
            return TokenProbeResult(state=TokenState.MISSING)

        cache_key = self._sso_cache_key_for_profile(connection.profile)
        if cache_key is None:
            # Non-SSO AWS profiles (shared credentials, credential_process,
            # env/role-backed profiles, etc.) have no offline token cache to
            # inspect. Let the live boto path decide whether credentials work.
            return TokenProbeResult(state=TokenState.CONNECTED)

        cache_file = self._sso_cache_dir / f"{cache_key}.json"
        if not cache_file.is_file():
            return TokenProbeResult(state=TokenState.MISSING)

        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # JSONDecodeError and UnicodeDecodeError are both ValueError.
            raise TokenLoadError(f"could not read SSO cache file {cache_file}") from exc
        if not isinstance(payload, dict):
            raise TokenLoadError(f"SSO cache file {cache_file} is not an object")

        expires_raw = payload.get("expiresAt")
        if not isinstance(expires_raw, str):
            return TokenProbeResult(state=TokenState.MISSING)

        try:
            expires_at = _parse_iso8601(expires_raw)
        except ValueError as exc:
            raise TokenLoadError(f"unparseable expiresAt in {cache_file}") from exc

        now = datetime.now(UTC)
        if expires_at - _SKEW_BUFFER <= now:
            if _refreshable_from_cache(payload, now):
                # botocore refreshes an expired access token from the cached refresh token while
                # the client registration is valid. That session is not expired; the live path
                # performs the refresh and reports any real failure.
                return TokenProbeResult(state=TokenState.CONNECTED, refreshable=True)
            return TokenProbeResult(state=TokenState.EXPIRED, expires_at=expires_at)
        return TokenProbeResult(state=TokenState.CONNECTED, expires_at=expires_at)

    def _sso_cache_key_for_profile(self, profile: str | None) -> str | None:
        """Resolve the SSO cache filename stem for an AWS profile.

        Looks at ``~/.aws/config`` for either ``sso_session = <name>`` (in
        which case the key is ``sha1(name)``) or ``sso_start_url = <url>``
        (in which case the key is ``sha1(url)``). Returns ``None`` if the
        profile has no SSO configuration or the config file is absent.
        """
        if profile is None:
            return None
        if not self._aws_config_path.is_file():
            return None

        # ``RawConfigParser``, matching ``botocore.configloader.raw_config_parse``:
        # botocore never interpolates AWS config values, and ``ConfigParser``
        # does. A percent-encoded ``sso_start_url`` -- an ordinary shape for a
        # tenant-qualified start URL -- makes ``.get()`` raise
        # ``InterpolationSyntaxError``. Every ``probe_token`` caller catches
        # broadly, so that surfaced as ``TokenState.MISSING``: the AWS CLI works
        # and the TUI reports no credentials.
        #
        # The read is guarded for the same reason as
        # ``connection_resolver._read_ini``: ``~/.aws/config`` is written by
        # other tools and by hand, so a duplicate option, a missing section
        # header, or a bad encoding is an ordinary state here, not an
        # exceptional one. The two modules read the same file and must not hold
        # opposite policies about it.
        parser = configparser.RawConfigParser()
        try:
            parser.read(self._aws_config_path, encoding="utf-8-sig")
        except (configparser.Error, OSError, UnicodeDecodeError) as exc:
            _logger.warning(
                "ignoring unreadable AWS config while resolving the SSO cache key",
                extra={"path": str(self._aws_config_path), "error_type": type(exc).__name__},
            )
            return None

        # Find the section by the name botocore parses from each header, so
        # ``[profile "dev team"]`` defines ``dev team``. As in botocore, a later
        # section for the same profile replaces an earlier one.
        section: str | None = None
        for candidate in parser.sections():
            if config_profile_name(candidate) == profile:
                section = candidate
        if section is None:
            return None

        sso_session = parser.get(section, "sso_session", fallback=None)
        if sso_session:
            return _sha1(sso_session)
        start_url = parser.get(section, "sso_start_url", fallback=None)
        if start_url:
            return _sha1(start_url)
        return None

    # ------------------------------------------------------------------
    # Client lifecycle
    # ------------------------------------------------------------------

    async def client(
        self, connection: Connection, service: str
    ) -> AbstractAsyncContextManager[Any]:
        """Return an aioboto3 client context manager for ``service``.

        The aioboto3 session for the connection's credential route is reused, so botocore
        resolves the credentials once rather than on every request. A credential failure
        drops that session, and :meth:`drop_cached_sessions` drops all of them (Retry).
        Each opened client is tracked so :meth:`aclose_all_clients` can ``__aexit__`` them
        all on app shutdown.
        """
        boto_config = BotoConfig(
            s3={"addressing_style": "path" if connection.force_path_style else "auto"},
            retries={"total_max_attempts": 6, "mode": "adaptive"},
            connect_timeout=10,
            read_timeout=60,
            user_agent_extra=f"aws-tui/{__version__}",
        )
        if connection.kind not in {"aws", "s3-compatible"}:
            raise ValueError(f"unsupported connection kind: {connection.kind!r}")

        key = _session_key(connection)
        session = self._sessions.get(key)
        if session is None:
            session = _new_session(connection)
            self._sessions[key] = session
        if connection.kind == "aws":
            client_cm = session.client(service, config=boto_config)
        else:
            client_cm = session.client(
                service,
                endpoint_url=connection.endpoint_url,
                verify=connection.verify_tls,
                config=boto_config,
            )
        return _TrackedClientCM(
            client_cm,
            self._open_clients,
            on_failure=partial(self._forget_session_after_failure, key, session),
        )

    def drop_cached_sessions(self) -> None:
        """Forget every cached session, so the next call resolves credentials again.

        Retry active source credentials calls this after the user has logged in again.
        """
        self._sessions.clear()

    def _forget_session_after_failure(self, key: str, session: Any, error: BaseException) -> None:
        if _is_credential_failure(error) and self._sessions.get(key) is session:
            del self._sessions[key]

    async def aclose_all_clients(self) -> None:
        """Exit every still-open client context manager. Safe to call twice."""
        # Pop each entry as it's successfully closed so a CancelledError
        # interrupting the loop leaves the unclosed survivors in the
        # registry for a re-entrant aclose to retry. The prior
        # "clear-up-front" approach silently leaked the unfinished CMs
        # on cancellation — open sockets / botocore client sessions
        # would live until process exit.
        for cm in reversed(tuple(self._open_clients)):
            try:
                await cm.__aexit__(None, None, None)
            except Exception as exc:
                # Shutdown is best-effort by design (the user has already
                # asked us to quit), but a silent suppress hid genuine
                # leaks. Log so crash-dump triage has a signal.
                _logger.warning(
                    "aws_session.aclose_failed",
                    extra={"error": str(exc), "error_type": type(exc).__name__},
                )
            except BaseException:
                raise


def _refreshable_from_cache(payload: dict[str, Any], now: datetime) -> bool:
    """Whether the cached token can be refreshed, using botocore's own preconditions."""
    if not all(payload.get(key) for key in ("refreshToken", "clientId", "clientSecret")):
        return False
    registration = payload.get("registrationExpiresAt")
    if not isinstance(registration, str):
        return False
    try:
        return _parse_iso8601(registration) > now
    except ValueError:
        return False


def _parse_iso8601(value: str) -> datetime:
    """Parse the SSO cache's ISO-8601 timestamp.

    The SSO token provider writes ``YYYY-MM-DDTHH:MM:SSZ``. botocore's generic
    ``JSONFileCache`` writes ``strftime("%Y-%m-%dT%H:%M:%S%Z")``, which ends in
    ``UTC``, and botocore reads both forms. A trailing ``Z``, ``UTC`` or
    `` UTC`` therefore means ``+00:00``.
    """
    normalized = value
    for suffix in (" UTC", "UTC", "Z"):
        if value.endswith(suffix):
            normalized = value.removesuffix(suffix) + "+00:00"
            break
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _session_key(connection: Connection) -> str:
    """Name the credential route of a connection by digest, so no secret is kept as a key."""
    fields: tuple[str | None, ...]
    if connection.kind == "aws":
        fields = (connection.kind, connection.profile, connection.region)
    else:
        fields = (
            connection.kind,
            connection.access_key_id,
            connection.secret_access_key,
            connection.session_token,
            connection.region,
        )
    return hashlib.sha256(json.dumps(fields).encode("utf-8")).hexdigest()


def _new_session(connection: Connection) -> Any:
    if connection.kind == "aws":
        return aioboto3.Session(profile_name=connection.profile, region_name=connection.region)
    return aioboto3.Session(
        aws_access_key_id=connection.access_key_id,
        aws_secret_access_key=connection.secret_access_key,
        aws_session_token=connection.session_token,
        region_name=connection.region,
    )


def _is_credential_failure(error: BaseException) -> bool:
    if isinstance(error, _CREDENTIAL_EXCEPTIONS):
        return True
    if isinstance(error, botocore.exceptions.ClientError):
        return error.response.get("Error", {}).get("Code") in _AUTH_ERROR_CODES
    return False


class _TrackedClientCM(AbstractAsyncContextManager[Any]):
    """Wraps an aioboto3 client CM so we can de-register it on exit.

    ``on_failure`` sees an error that leaves the client block or stops it entering.
    """

    def __init__(
        self,
        inner: AbstractAsyncContextManager[Any],
        registry: list[AbstractAsyncContextManager[Any]],
        on_failure: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._inner = inner
        self._registry = registry
        self._on_failure = on_failure
        self._client: Any = None

    async def __aenter__(self) -> Any:
        try:
            self._client = await self._inner.__aenter__()
        except BaseException as exc:
            self._report_failure(exc)
            raise
        if self not in self._registry:
            self._registry.append(self)
        return self._client

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        if exc is not None:
            self._report_failure(exc)
        result = await self._inner.__aexit__(exc_type, exc, tb)
        with contextlib.suppress(ValueError):
            self._registry.remove(self)
        self._client = None
        return result

    def _report_failure(self, error: BaseException) -> None:
        if self._on_failure is not None:
            self._on_failure(error)


__all__ = [
    "AuthExpiredError",
    "AwsSession",
    "TokenLoadError",
    "TokenProbeResult",
    "TokenState",
]
