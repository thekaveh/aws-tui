"""Unit tests for AwsSession — SSO cache probe and client lifecycle."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from botocore.exceptions import ClientError, NoCredentialsError

from aws_tui.infra.aws_session import (
    AwsSession,
    TokenProbeResult,
    TokenState,
)
from aws_tui.infra.connection_resolver import Connection


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _write_cache_entry(
    cache_dir: Path,
    *,
    cache_key: str,
    expires_at: datetime,
    access_token: str = "fake-access-token",
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{cache_key}.json"
    path.write_text(
        json.dumps(
            {
                "accessToken": access_token,
                "expiresAt": expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_aws_config_with_sso(
    aws_config_path: Path,
    *,
    profile: str,
    sso_session: str | None = None,
    sso_start_url: str | None = None,
) -> None:
    aws_config_path.parent.mkdir(parents=True, exist_ok=True)
    if sso_session is not None:
        body = (
            f"[profile {profile}]\nsso_session = {sso_session}\n"
            f"[sso-session {sso_session}]\nsso_start_url = https://example.awsapps.com/start\n"
        )
    else:
        body = f"[profile {profile}]\nsso_start_url = {sso_start_url}\n"
    aws_config_path.write_text(body, encoding="utf-8")


def _aws_conn(profile: str = "dev", region: str = "us-east-1") -> Connection:
    return Connection(
        name=profile,
        kind="aws",
        region=region,
        source="config",
        profile=profile,
    )


def _s3_conn(
    *,
    access_key_id: str | None = "AKIA",
    secret_access_key: str | None = "secret",
    session_token: str | None = "session",
    verify_tls: bool = True,
) -> Connection:
    return Connection(
        name="minio",
        kind="s3-compatible",
        region="us-east-1",
        source="config",
        endpoint_url="http://localhost:9000",
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token,
        force_path_style=True,
        verify_tls=verify_tls,
    )


class TestProbeTokenAws:
    def test_default_config_path_expands_environment_variables(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("AWS_TEST_ROOT", str(tmp_path))
        monkeypatch.setenv("AWS_CONFIG_FILE", "$AWS_TEST_ROOT/config")

        session = AwsSession()

        assert session._aws_config_path == tmp_path / "config"

    def test_present_empty_config_override_is_not_treated_as_unset(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("AWS_CONFIG_FILE", "")

        session = AwsSession()

        assert session._aws_config_path == Path()

    def test_default_config_path_honors_standard_aws_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        aws_cfg = tmp_path / "shared" / "config"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session="company-sso")
        cache_dir = tmp_path / "sso-cache"
        expires = datetime.now(UTC) + timedelta(hours=1)
        _write_cache_entry(cache_dir, cache_key=_sha1("company-sso"), expires_at=expires)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_cfg))

        result = AwsSession(sso_cache_dir=cache_dir).probe_token(_aws_conn())

        assert result.state is TokenState.CONNECTED

    def test_valid_token_returns_connected(self, tmp_path: Path) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        sso_session = "company-sso"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session=sso_session)
        cache_dir = tmp_path / "sso-cache"
        expires = datetime.now(UTC) + timedelta(hours=1)
        _write_cache_entry(cache_dir, cache_key=_sha1(sso_session), expires_at=expires)

        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        result = session.probe_token(_aws_conn())
        assert result.state is TokenState.CONNECTED
        assert result.expires_at is not None

    def test_bom_prefixed_config_returns_connected(self, tmp_path: Path) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        sso_session = "company-sso"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session=sso_session)
        body = aws_cfg.read_text(encoding="utf-8")
        aws_cfg.write_text(body, encoding="utf-8-sig")
        cache_dir = tmp_path / "sso-cache"
        expires = datetime.now(UTC) + timedelta(hours=1)
        _write_cache_entry(cache_dir, cache_key=_sha1(sso_session), expires_at=expires)

        result = AwsSession(
            sso_cache_dir=cache_dir,
            aws_config_path=aws_cfg,
        ).probe_token(_aws_conn())

        assert result.state is TokenState.CONNECTED

    def test_expired_token_returns_expired(self, tmp_path: Path) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        sso_session = "company-sso"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session=sso_session)
        cache_dir = tmp_path / "sso-cache"
        expires = datetime.now(UTC) - timedelta(hours=1)
        _write_cache_entry(cache_dir, cache_key=_sha1(sso_session), expires_at=expires)

        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        result = session.probe_token(_aws_conn())
        assert result.state is TokenState.EXPIRED

    def test_a_quoted_profile_header_finds_its_sso_cache_entry(self, tmp_path: Path) -> None:
        """``[profile "dev team"]`` defines ``dev team``, as botocore reads the header.

        The lookup searched for the literal section ``profile dev team``, found no SSO
        configuration, and reported an expired token as connected.
        """
        aws_cfg = tmp_path / ".aws" / "config"
        aws_cfg.parent.mkdir(parents=True)
        aws_cfg.write_text(
            '[profile "dev team"]\nsso_session = corp\n'
            "[sso-session corp]\nsso_start_url = https://example.awsapps.com/start\n",
            encoding="utf-8",
        )
        cache_dir = tmp_path / "sso-cache"
        expires = datetime.now(UTC) - timedelta(hours=1)
        _write_cache_entry(cache_dir, cache_key=_sha1("corp"), expires_at=expires)

        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        result = session.probe_token(_aws_conn("dev team"))
        assert result.state is TokenState.EXPIRED

    def test_missing_cache_file_returns_missing(self, tmp_path: Path) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session="company-sso")
        cache_dir = tmp_path / "sso-cache"
        cache_dir.mkdir(parents=True)
        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        result = session.probe_token(_aws_conn())
        assert result.state is TokenState.MISSING

    def test_profile_without_sso_returns_connected_for_live_boto_check(
        self, tmp_path: Path
    ) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        aws_cfg.parent.mkdir(parents=True)
        aws_cfg.write_text("[profile dev]\nregion = us-east-1\n", encoding="utf-8")
        session = AwsSession(
            sso_cache_dir=tmp_path / "cache",
            aws_config_path=aws_cfg,
        )
        result = session.probe_token(_aws_conn())
        assert result.state is TokenState.CONNECTED

    def test_start_url_fallback(self, tmp_path: Path) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        _write_aws_config_with_sso(
            aws_cfg,
            profile="dev",
            sso_session=None,
            sso_start_url="https://example.awsapps.com/start",
        )
        cache_dir = tmp_path / "sso-cache"
        expires = datetime.now(UTC) + timedelta(hours=1)
        _write_cache_entry(
            cache_dir,
            cache_key=_sha1("https://example.awsapps.com/start"),
            expires_at=expires,
        )
        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        result = session.probe_token(_aws_conn())
        assert result.state is TokenState.CONNECTED

    def test_skew_buffer_treats_about_to_expire_as_expired(self, tmp_path: Path) -> None:
        aws_cfg = tmp_path / ".aws" / "config"
        sso_session = "company-sso"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session=sso_session)
        cache_dir = tmp_path / "sso-cache"
        # 30 seconds in the future, but inside the 60-second skew buffer.
        expires = datetime.now(UTC) + timedelta(seconds=30)
        _write_cache_entry(cache_dir, cache_key=_sha1(sso_session), expires_at=expires)

        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        result = session.probe_token(_aws_conn())
        assert result.state is TokenState.EXPIRED

    @pytest.mark.parametrize("form", ["botocore", "UTC", " UTC"])
    def test_utc_suffixed_expiry_returns_connected(self, tmp_path: Path, form: str) -> None:
        """botocore's generic ``JSONFileCache`` writes ``expiresAt`` with ``%Z``.

        That form ends in ``UTC``, not ``Z``, and botocore reads it back with
        dateutil. The probe raised on it, so a working SSO source was reported
        as errored.
        """
        from botocore.utils import JSONFileCache
        from dateutil.tz import tzutc

        aws_cfg = tmp_path / ".aws" / "config"
        sso_session = "company-sso"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session=sso_session)
        cache_dir = tmp_path / "sso-cache"
        cache_file = cache_dir / f"{_sha1(sso_session)}.json"
        expires = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
        if form == "botocore":
            JSONFileCache(working_dir=str(cache_dir))[_sha1(sso_session)] = {
                "accessToken": "fake-access-token",
                "expiresAt": expires.astimezone(tzutc()),
            }
        else:
            cache_dir.mkdir(parents=True)
            cache_file.write_text(
                json.dumps(
                    {
                        "accessToken": "fake-access-token",
                        "expiresAt": expires.strftime("%Y-%m-%dT%H:%M:%S") + form,
                    }
                ),
                encoding="utf-8",
            )
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        assert cached["expiresAt"].endswith("UTC")

        result = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg).probe_token(
            _aws_conn()
        )

        assert result.state is TokenState.CONNECTED
        assert result.expires_at == expires

    def test_percent_in_the_start_url_still_resolves_the_cache_key(self, tmp_path: Path) -> None:
        """A percent-encoded ``sso_start_url`` must not break token discovery.

        botocore parses ``~/.aws/config`` with ``RawConfigParser`` and never
        interpolates. Using ``ConfigParser`` here made ``.get()`` raise
        ``InterpolationSyntaxError`` on a tenant-qualified start URL; every
        ``probe_token`` caller catches broadly, so a perfectly good SSO profile
        reported ``MISSING`` -- the AWS CLI worked and the TUI said it had no
        credentials.
        """
        aws_cfg = tmp_path / ".aws" / "config"
        start_url = "https://corp.awsapps.com/start#/?tenant=a%20b"
        _write_aws_config_with_sso(
            aws_cfg, profile="dev", sso_session=None, sso_start_url=start_url
        )
        cache_dir = tmp_path / "sso-cache"
        _write_cache_entry(
            cache_dir,
            cache_key=_sha1(start_url),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

        session = AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg)
        assert session.probe_token(_aws_conn()).state is TokenState.CONNECTED

    def test_malformed_aws_config_degrades_instead_of_raising(self, tmp_path: Path) -> None:
        """``~/.aws/config`` is hand-edited; a duplicate option is ordinary.

        ``ConnectionResolver._read_ini`` already tolerates this. The two modules
        read the same file and must not hold opposite policies about it.

        An unreadable config degrades to the same state as an absent one --
        "this profile has no SSO configuration", so there is no token to
        check -- rather than raising out of ``probe_token``.
        """
        aws_cfg = tmp_path / ".aws" / "config"
        aws_cfg.parent.mkdir(parents=True, exist_ok=True)
        aws_cfg.write_text(
            "[profile dev]\nsso_start_url = https://a/\nsso_start_url = https://b/\n",
            encoding="utf-8",
        )

        session = AwsSession(sso_cache_dir=tmp_path / "sso-cache", aws_config_path=aws_cfg)
        assert session.probe_token(_aws_conn()).state is TokenState.CONNECTED


class TestProbeTokenS3Compatible:
    def test_present_keys_returns_connected(self, tmp_path: Path) -> None:
        session = AwsSession(sso_cache_dir=tmp_path)
        result = session.probe_token(_s3_conn())
        assert result == TokenProbeResult(state=TokenState.CONNECTED)

    def test_missing_keys_returns_missing(self, tmp_path: Path) -> None:
        session = AwsSession(sso_cache_dir=tmp_path)
        result = session.probe_token(_s3_conn(access_key_id=None, secret_access_key=None))
        assert result.state is TokenState.MISSING

    def test_partial_keys_returns_missing(self, tmp_path: Path) -> None:
        session = AwsSession(sso_cache_dir=tmp_path)
        result = session.probe_token(_s3_conn(secret_access_key=None))
        assert result.state is TokenState.MISSING


class TestClientLifecycle:
    async def test_enter_failure_deregisters_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class FakeCM:
            async def __aenter__(self) -> Any:
                raise RuntimeError("enter failed")

            async def __aexit__(self, *_args: Any) -> None:
                raise AssertionError("unentered client must not be closed")

        class FakeSession:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def client(self, *_args: Any, **_kwargs: Any) -> Any:
                return FakeCM()

        import aioboto3

        monkeypatch.setattr(aioboto3, "Session", FakeSession)
        session = AwsSession(sso_cache_dir=tmp_path)
        cm = await session.client(_aws_conn(), "s3")

        with pytest.raises(RuntimeError, match="enter failed"):
            await cm.__aenter__()
        assert session._open_clients == []

    async def test_exit_failure_remains_tracked_for_shutdown_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exit_attempts = 0

        class FakeCM:
            async def __aenter__(self) -> Any:
                return object()

            async def __aexit__(self, *_args: Any) -> None:
                nonlocal exit_attempts
                exit_attempts += 1
                if exit_attempts == 1:
                    raise RuntimeError("exit failed")

        class FakeSession:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def client(self, *_args: Any, **_kwargs: Any) -> Any:
                return FakeCM()

        import aioboto3

        monkeypatch.setattr(aioboto3, "Session", FakeSession)
        session = AwsSession(sso_cache_dir=tmp_path)
        cm = await session.client(_aws_conn(), "s3")
        await cm.__aenter__()

        with pytest.raises(RuntimeError, match="exit failed"):
            await cm.__aexit__(None, None, None)
        assert session._open_clients == [cm]

        await session.aclose_all_clients()
        assert exit_attempts == 2
        assert session._open_clients == []

    async def test_aclose_all_clients_awaits_each_opened_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Two fake client context managers that record __aexit__ calls.
        exits: list[str] = []

        class FakeCM:
            def __init__(self, name: str) -> None:
                self.name = name

            async def __aenter__(self) -> Any:
                return MagicMock(name=f"client-{self.name}")

            async def __aexit__(self, *_args: Any) -> None:
                exits.append(self.name)

        cms = iter([FakeCM("a"), FakeCM("b")])

        class FakeSession:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def client(self, *_args: Any, **_kwargs: Any) -> Any:
                return next(cms)

        import aioboto3

        monkeypatch.setattr(aioboto3, "Session", FakeSession)

        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn()
        cm1 = await session.client(conn, "s3")
        cm2 = await session.client(conn, "ec2")
        # Enter both so they're tracked as "open".
        await cm1.__aenter__()
        await cm2.__aenter__()
        await session.aclose_all_clients()
        assert sorted(exits) == ["a", "b"]

    async def test_client_constructs_aws_session_with_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        class FakeSession:
            def __init__(self, **kwargs: Any) -> None:
                captured["session_kwargs"] = kwargs

            def client(self, service: str, **kwargs: Any) -> Any:
                captured["service"] = service
                captured["client_kwargs"] = kwargs
                return AsyncMock()

        import aioboto3

        monkeypatch.setattr(aioboto3, "Session", FakeSession)

        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn(profile="kaveh-dev", region="us-west-2")
        await session.client(conn, "s3")
        assert captured["session_kwargs"] == {
            "profile_name": "kaveh-dev",
            "region_name": "us-west-2",
        }
        assert captured["service"] == "s3"

    async def test_client_constructs_s3_compat_session_with_static_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        class FakeSession:
            def __init__(self, **kwargs: Any) -> None:
                captured["session_kwargs"] = kwargs

            def client(self, service: str, **kwargs: Any) -> Any:
                captured["service"] = service
                captured["client_kwargs"] = kwargs
                return AsyncMock()

        import aioboto3

        monkeypatch.setattr(aioboto3, "Session", FakeSession)

        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _s3_conn(verify_tls=False)
        await session.client(conn, "s3")
        sess_kwargs = captured["session_kwargs"]
        assert sess_kwargs["aws_access_key_id"] == "AKIA"
        assert sess_kwargs["aws_secret_access_key"] == "secret"
        assert sess_kwargs["aws_session_token"] == "session"
        assert sess_kwargs["region_name"] == "us-east-1"
        client_kwargs = captured["client_kwargs"]
        assert client_kwargs["endpoint_url"] == "http://localhost:9000"
        assert client_kwargs["verify"] is False
        # Force-path-style propagates through botocore Config.
        assert "config" in client_kwargs


@pytest.fixture
def fake_login(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], dict[str, Any]]:
    """Fake aioboto3 sessions that resolve the login once, as botocore caches credentials."""
    import aioboto3

    created: list[Any] = []
    login: dict[str, Any] = {"value": "first-login", "enter_error": None}

    class FakeClient:
        def __init__(self, credentials: str) -> None:
            self.credentials = credentials

        async def whoami(self) -> str:
            return self.credentials

    class FakeCM:
        def __init__(self, credentials: str) -> None:
            self._credentials = credentials

        async def __aenter__(self) -> FakeClient:
            if login["enter_error"] is not None:
                raise login["enter_error"]
            return FakeClient(self._credentials)

        async def __aexit__(self, *_args: Any) -> None:
            return None

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.credentials = login["value"]
            created.append(self)

        def client(self, *_args: Any, **_kwargs: Any) -> FakeCM:
            return FakeCM(self.credentials)

    monkeypatch.setattr(aioboto3, "Session", FakeSession)
    return created, login


async def _who(session: AwsSession, connection: Connection) -> str:
    async with await session.client(connection, "athena") as client:
        return await client.whoami()


class TestSessionCache:
    async def test_consecutive_calls_on_one_connection_share_one_session(
        self, tmp_path: Path, fake_login: tuple[list[Any], dict[str, Any]]
    ) -> None:
        created, _login = fake_login
        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn()

        assert await _who(session, conn) == "first-login"
        assert await _who(session, conn) == "first-login"
        assert len(created) == 1

    async def test_a_credential_error_drops_the_session_so_a_new_login_is_read(
        self, tmp_path: Path, fake_login: tuple[list[Any], dict[str, Any]]
    ) -> None:
        created, login = fake_login
        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn()
        assert await _who(session, conn) == "first-login"

        with pytest.raises(NoCredentialsError):
            async with await session.client(conn, "athena"):
                raise NoCredentialsError()
        login["value"] = "second-login"  # the user runs aws sso login

        assert await _who(session, conn) == "second-login"
        assert len(created) == 2

    async def test_a_credential_failure_on_enter_also_drops_the_session(
        self, tmp_path: Path, fake_login: tuple[list[Any], dict[str, Any]]
    ) -> None:
        created, login = fake_login
        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn()
        assert await _who(session, conn) == "first-login"

        login["enter_error"] = ClientError(
            {"Error": {"Code": "ExpiredTokenException", "Message": "expired"}}, "Athena"
        )
        with pytest.raises(ClientError):
            await _who(session, conn)
        login["enter_error"] = None
        login["value"] = "second-login"

        assert await _who(session, conn) == "second-login"
        assert len(created) == 2

    async def test_an_ordinary_error_keeps_the_session(
        self, tmp_path: Path, fake_login: tuple[list[Any], dict[str, Any]]
    ) -> None:
        created, login = fake_login
        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn()
        assert await _who(session, conn) == "first-login"

        with pytest.raises(RuntimeError, match="boom"):
            async with await session.client(conn, "athena"):
                raise RuntimeError("boom")
        login["value"] = "second-login"

        assert await _who(session, conn) == "first-login"
        assert len(created) == 1

    async def test_retry_active_source_credentials_drops_every_session(
        self, tmp_path: Path, fake_login: tuple[list[Any], dict[str, Any]]
    ) -> None:
        created, login = fake_login
        session = AwsSession(sso_cache_dir=tmp_path)
        conn = _aws_conn()
        assert await _who(session, conn) == "first-login"

        session.drop_cached_sessions()  # the Retry action, after aws sso login
        login["value"] = "second-login"

        assert await _who(session, conn) == "second-login"
        assert len(created) == 2

    async def test_each_connection_and_its_source_use_their_own_session(
        self, tmp_path: Path, fake_login: tuple[list[Any], dict[str, Any]]
    ) -> None:
        created, _login = fake_login
        session = AwsSession(sso_cache_dir=tmp_path)
        dev = _aws_conn(profile="dev")
        prod = _aws_conn(profile="prod")

        await _who(session, dev)
        await _who(session, prod)
        await _who(session, dev)
        # A connection whose source (profile) changed authenticates with the new source.
        moved = _aws_conn(profile="sandbox")
        await _who(session, moved)

        assert [record.kwargs["profile_name"] for record in created] == [
            "dev",
            "prod",
            "sandbox",
        ]


class TestRefreshableSsoCache:
    def _cache_with(self, tmp_path: Path, extra: dict) -> tuple[AwsSession, Path, str]:
        aws_cfg = tmp_path / ".aws" / "config"
        sso_session = "company-sso"
        _write_aws_config_with_sso(aws_cfg, profile="dev", sso_session=sso_session)
        cache_dir = tmp_path / "sso-cache"
        cache_dir.mkdir(parents=True)
        payload = {
            "accessToken": "stale",
            "expiresAt": (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **extra,
        }
        (cache_dir / f"{_sha1(sso_session)}.json").write_text(json.dumps(payload), encoding="utf-8")
        return AwsSession(sso_cache_dir=cache_dir, aws_config_path=aws_cfg), cache_dir, sso_session

    def test_expired_access_token_with_a_valid_refresh_path_is_not_an_expired_session(
        self, tmp_path: Path
    ) -> None:
        """An expired access token was reported as an expired session, though botocore refreshes it.

        With a refresh token, client credentials and a registration still in the future, botocore
        refreshes the token itself. The live path is left to do that, so the session is not
        reported as expired.
        """
        future = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        session, _, _ = self._cache_with(
            tmp_path,
            {
                "refreshToken": "r",
                "clientId": "c",
                "clientSecret": "s",
                "registrationExpiresAt": future,
            },
        )

        assert session.probe_token(_aws_conn()).state is TokenState.CONNECTED

    def test_expired_access_token_without_a_refresh_path_stays_expired(
        self, tmp_path: Path
    ) -> None:
        session, _, _ = self._cache_with(tmp_path, {})

        assert session.probe_token(_aws_conn()).state is TokenState.EXPIRED

    def test_non_object_or_undecodable_cache_is_a_token_load_error(self, tmp_path: Path) -> None:
        """A JSON list or invalid UTF-8 escaped as AttributeError or UnicodeDecodeError."""
        from aws_tui.infra.aws_session import TokenLoadError

        for raw in (b"[1, 2]", b"\xff\xfe"):
            session, cache_dir, sso_session = self._cache_with(tmp_path / raw.hex(), {})
            (cache_dir / f"{_sha1(sso_session)}.json").write_bytes(raw)
            with pytest.raises(TokenLoadError):
                session.probe_token(_aws_conn())
