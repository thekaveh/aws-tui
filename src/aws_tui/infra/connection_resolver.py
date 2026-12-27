"""Connection discovery + credential dispatch.

The resolver is the only place that knows how to merge explicit
``[connections.*]`` entries with auto-discovered AWS profiles (from
``~/.aws/{config,credentials}``) and how to dereference the
``credentials`` field of an ``s3-compatible`` entry against the four
supported sources (keychain, env, aws-profile, static).

The resolver returns :class:`Connection` instances — a flat, ready-to-use
view that downstream layers (``AwsSession``, the ConnectionPicker VM) can
consume without thinking about config files or secret stores.
"""

from __future__ import annotations

import builtins
import configparser
import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from aws_tui.infra.aws_config_sections import config_profile_name
from aws_tui.infra.config_store import Config, ConfigError, ConfigStore, ConnectionEntry
from aws_tui.infra.keychain import KeychainBackend
from aws_tui.infra.redaction import safe_endpoint_display

_logger = logging.getLogger(__name__)


def _is_aws_file(path: Path, source: str, invalid_sources: set[str] | None) -> bool:
    """Collect discovery stat failures without changing list's exceptions."""
    try:
        return path.is_file()
    except OSError:
        if invalid_sources is None:
            raise
        invalid_sources.add(source)
        return False


def _read_ini(parser: configparser.RawConfigParser, path: Path, *, quiet: bool = False) -> bool:
    """Read an AWS ini file, tolerating a malformed one.

    ``~/.aws/config`` is written by other tools and by hand, so a duplicate
    option or a bad encoding is an ordinary state, not an exceptional one.
    Letting ``configparser`` raise here escaped through
    ``ConnectionResolver.list()`` into every caller. ``app.py`` guards the call
    sites it owns so boot survives, but ``S3ConnectionsVM.connections`` is read
    from ``S3ConnectionsPanel.compose()`` — and a ``compose()`` failure is not
    delivered to the mount awaiter, so it bypassed the mount guard and reached
    ``_handle_exception``, tearing the session down. Opening Settings, the one
    screen that could repair the connections, killed the app.
    """
    try:
        # ConfigParser.read silently skips file-open errors. Open explicitly
        # so discovery can report unreadable files while list stays tolerant.
        with path.open(encoding="utf-8-sig") as file:
            parser.read_file(file)
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        # An unreadable file contributes no profiles, as the AWS CLI rejects the whole file.
        # Keeping the prefix parsed before the bad line would list profiles the CLI refuses.
        for section in tuple(parser.sections()):
            parser.remove_section(section)
        for option in tuple(parser.defaults()):
            parser.remove_option(parser.default_section, option)
        if not quiet:
            _logger.warning(
                "ignoring unreadable AWS ini file",
                extra={"path": str(path), "error_type": type(exc).__name__},
            )
        return False
    return True


SOURCE_CONFIG: Final[str] = "config"
SOURCE_AUTO: Final[str] = "auto-aws-profile"

_DEFAULT_REGION: Final[str] = "us-east-1"


def blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class ConnectionNotFound(Exception):
    """Raised when ``resolve`` cannot find a connection."""


@dataclass(frozen=True, slots=True, repr=False)
class Connection:
    """Fully-resolved connection ready for an :class:`AwsSession`.

    A custom ``__repr__`` redacts ``access_key_id``,
    ``secret_access_key``, and ``session_token`` — the default
    dataclass repr inlines every
    field verbatim, so an unhandled exception that surfaces a
    ``Connection`` (logger, REPL, traceback) would otherwise leak
    plaintext credentials. ``eq``, ``hash``, and slot layout are
    unchanged.
    """

    name: str
    kind: str
    region: str
    source: str
    profile: str | None = None
    endpoint_url: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None
    force_path_style: bool = False
    verify_tls: bool = True
    protected: bool = False

    def __repr__(self) -> str:
        # Mirror the dataclass-default shape but mask secret fields.
        # ``"***"`` if a value is present, ``None`` otherwise —
        # the presence/absence is itself useful debugging information
        # and doesn't leak the secret.
        masked_id = "***" if self.access_key_id else None
        masked_secret = "***" if self.secret_access_key else None
        masked_token = "***" if self.session_token else None
        return (
            f"Connection(name={self.name!r}, kind={self.kind!r}, "
            f"region={self.region!r}, source={self.source!r}, "
            f"profile={self.profile!r}, "
            f"endpoint_url={safe_endpoint_display(self.endpoint_url)!r}, "
            f"access_key_id={masked_id!r}, "
            f"secret_access_key={masked_secret!r}, "
            f"session_token={masked_token!r}, "
            f"force_path_style={self.force_path_style!r}, "
            f"verify_tls={self.verify_tls!r})"
        )


@dataclass(frozen=True)
class ConnectionDiscovery:
    """Read-only local connections and safe invalid-source diagnostics."""

    connections: tuple[Connection, ...]
    invalid_sources: tuple[str, ...] = ()
    # What is wrong with config.toml. Names the table and key. An invalid ``kind`` is the only
    # value it repeats.
    config_error: str | None = None


def _default_aws_config_path() -> Path:
    configured = os.environ.get("AWS_CONFIG_FILE")
    if configured is not None:
        return Path(os.path.expandvars(configured)).expanduser()
    return Path.home() / ".aws" / "config"


def _default_aws_credentials_path() -> Path:
    configured = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    if configured is not None:
        return Path(os.path.expandvars(configured)).expanduser()
    return Path.home() / ".aws" / "credentials"


def _default_aws_region() -> str:
    return (os.environ.get("AWS_DEFAULT_REGION") or "").strip() or _DEFAULT_REGION


class ConnectionResolver:
    """Union explicit config + auto-discovered AWS profiles.

    Explicit entries win on name collision; auto entries are tagged
    ``source="auto-aws-profile"``, which the first-run screen shows.
    """

    def __init__(
        self,
        *,
        config_store: ConfigStore,
        keychain: KeychainBackend | None = None,
        aws_config_path: Path | None = None,
        aws_credentials_path: Path | None = None,
        read_credentials: bool = True,
        quiet_discovery: bool = False,
    ) -> None:
        self._config_store: ConfigStore = config_store
        self._quiet_discovery = quiet_discovery
        self._read_credentials = read_credentials
        self._keychain: KeychainBackend | None = keychain
        self._aws_config_path: Path = (
            aws_config_path if aws_config_path is not None else _default_aws_config_path()
        )
        self._aws_credentials_path: Path = (
            aws_credentials_path
            if aws_credentials_path is not None
            else _default_aws_credentials_path()
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def list(self, *, metadata_only: bool = False) -> builtins.list[Connection]:
        """Return the union of explicit and auto-discovered connections.

        ``metadata_only`` returns the same sources without reading any secret,
        for callers that need only names, kinds and regions.
        """
        return self._merge_connections(
            self._explicit_connections(self._config_store.load(), metadata_only=metadata_only)
        )

    def list_metadata(self) -> builtins.list[Connection]:
        """List source identities without dereferencing their credentials."""
        return self._merge_connections(
            self._explicit_connections(self._config_store.load(), metadata_only=True)
        )

    def discover(self, *, metadata_only: bool = False) -> ConnectionDiscovery:
        """Read fresh local sources, retaining usable connections on file errors.

        ``metadata_only`` reads no secret, so a failed keychain read cannot fail the call.
        """
        invalid_sources: set[str] = set()
        config_error: str | None = None
        try:
            cfg = self._config_store.load()
        except (ConfigError, OSError, UnicodeDecodeError, TypeError) as exc:
            invalid_sources.add("app-config")
            config_error = str(exc) if isinstance(exc, ConfigError) else None
            explicit = []
        else:
            explicit = self._explicit_connections(cfg, invalid_sources, metadata_only=metadata_only)
        connections = self._merge_connections(explicit, invalid_sources)
        return ConnectionDiscovery(
            connections=tuple(connections),
            invalid_sources=tuple(
                source
                for source in ("app-config", "aws-config", "aws-credentials")
                if source in invalid_sources
            ),
            config_error=config_error,
        )

    def _merge_connections(
        self, explicit: builtins.list[Connection], invalid_sources: set[str] | None = None
    ) -> builtins.list[Connection]:
        explicit_names = {c.name for c in explicit}
        autos = [c for c in self._auto_connections(invalid_sources) if c.name not in explicit_names]
        return [*explicit, *autos]

    def resolve(self, name: str) -> Connection:
        """Return the connection named ``name`` or raise :class:`ConnectionNotFound`.

        Reads the secrets of this source only, as :meth:`resolve_selected` does; a failed
        read of another source's secrets cannot fail it.
        """
        return self.resolve_selected(name)

    def resolve_selected(self, name: str) -> Connection:
        """Resolve one exact source without dereferencing unrelated secrets."""
        cfg = self._config_store.load()
        entry = cfg.connections.get(name)
        if entry is not None:
            selected = replace(cfg, connections={name: entry})
            return self._explicit_connections(selected)[0]
        for connection in self._auto_connections():
            if connection.name == name:
                return connection
        raise ConnectionNotFound(name)

    def resolve_selected_metadata(self, name: str) -> Connection:
        """Resolve one exact source without dereferencing any credentials."""
        cfg = self._config_store.load()
        entry = cfg.connections.get(name)
        if entry is not None:
            return self._explicit_connections(
                replace(cfg, connections={name: entry}), metadata_only=True
            )[0]
        return self.resolve_profile(name)

    def resolve_profile(self, name: str, *, strict: bool = False) -> Connection:
        """Resolve a discovered profile; strict admission refuses malformed sources."""
        invalid_sources: set[str] = set()
        connections = self._auto_connections(invalid_sources if strict else None)
        if invalid_sources:
            raise ConfigError("AWS profile source cannot be verified")
        for connection in connections:
            if connection.profile == name:
                entry = self._config_store.load().connections.get(connection.name)
                protected = bool(
                    entry is not None
                    and entry.kind == "aws"
                    and entry.profile == connection.profile
                    and entry.protected
                )
                return replace(connection, protected=protected)
        raise ConnectionNotFound(name)

    def resolve_default(self) -> Connection | None:
        """Apply startup precedence while dereferencing only the selected source."""
        cfg = self._config_store.load()
        autos = self._auto_connections()
        names = {*cfg.connections, *(connection.name for connection in autos)}
        if cfg.defaults.connection in names:
            return self.resolve_selected(cfg.defaults.connection)
        profile = (
            os.environ.get("AWS_DEFAULT_PROFILE") or os.environ.get("AWS_PROFILE") or ""
        ).strip()
        if profile:
            alias = next(
                (
                    entry.name
                    for entry in cfg.connections.values()
                    if entry.kind == "aws" and entry.profile == profile
                ),
                None,
            )
            if alias is not None:
                return self.resolve_selected(alias)
            selected = next(
                (
                    connection
                    for connection in autos
                    if connection.profile == profile and connection.name not in cfg.connections
                ),
                None,
            )
            if selected is not None:
                return selected
        if cfg.connections:
            return self.resolve_selected(next(iter(cfg.connections)))
        return next(iter(autos), None)

    # ------------------------------------------------------------------
    # Explicit (from config.toml)
    # ------------------------------------------------------------------

    def _explicit_connections(
        self, cfg: Config, invalid_sources: set[str] | None = None, *, metadata_only: bool = False
    ) -> builtins.list[Connection]:
        out: list[Connection] = []
        for entry in cfg.connections.values():
            if entry.kind == "aws":
                out.append(
                    Connection(
                        name=entry.name,
                        kind="aws",
                        region=entry.region
                        or self._profile_region(entry.profile, invalid_sources)
                        or _default_aws_region(),
                        source=SOURCE_CONFIG,
                        profile=entry.profile,
                        protected=entry.protected,
                    )
                )
            elif entry.kind == "s3-compatible":
                access_key_id, secret_access_key, session_token = (
                    self._dispatch_s3_credentials(entry, invalid_sources)
                    if self._read_credentials and not metadata_only
                    else (None, None, None)
                )
                out.append(
                    Connection(
                        name=entry.name,
                        kind="s3-compatible",
                        region=entry.region or _DEFAULT_REGION,
                        source=SOURCE_CONFIG,
                        endpoint_url=entry.endpoint_url,
                        access_key_id=access_key_id,
                        secret_access_key=secret_access_key,
                        session_token=session_token,
                        force_path_style=entry.force_path_style,
                        verify_tls=entry.verify_tls,
                        protected=entry.protected,
                    )
                )
        return out

    # ------------------------------------------------------------------
    # Auto-discovery (from ~/.aws/config + ~/.aws/credentials)
    # ------------------------------------------------------------------

    def _auto_connections(
        self, invalid_sources: set[str] | None = None
    ) -> builtins.list[Connection]:
        profiles = self._discover_aws_profiles(invalid_sources)
        return [
            Connection(
                name=name,
                kind="aws",
                region=region or _default_aws_region(),
                source=SOURCE_AUTO,
                profile=name,
            )
            for name, region in profiles.items()
        ]

    def _discover_aws_profiles(
        self, invalid_sources: set[str] | None = None
    ) -> dict[str, str | None]:
        """Return {profile_name: region_or_None} from AWS config + credentials.

        Honours the AWS CLI convention that profiles in ``~/.aws/config``
        are named ``[profile <name>]`` except for ``[default]``, while
        ``~/.aws/credentials`` uses plain ``[<name>]`` everywhere. Config
        headers are parsed as botocore parses them (see
        :mod:`aws_tui.infra.aws_config_sections`), so every listed profile opens.
        """
        profiles: dict[str, str | None] = {}

        cfg_parser = configparser.RawConfigParser()
        if _is_aws_file(self._aws_config_path, "aws-config", invalid_sources):
            if (
                not _read_ini(cfg_parser, self._aws_config_path, quiet=self._quiet_discovery)
                and invalid_sources is not None
            ):
                invalid_sources.add("aws-config")
            for section in cfg_parser.sections():
                name = config_profile_name(section)
                if name is None:
                    # Skip [sso-session ...] and other non-profile sections.
                    continue
                region = cfg_parser.get(section, "region", fallback=None)
                profiles[name] = region

        creds_parser = configparser.RawConfigParser()
        if _is_aws_file(self._aws_credentials_path, "aws-credentials", invalid_sources):
            if (
                not _read_ini(creds_parser, self._aws_credentials_path, quiet=self._quiet_discovery)
                and invalid_sources is not None
            ):
                invalid_sources.add("aws-credentials")
            for section in creds_parser.sections():
                # botocore merges a credentials section over the config profile.
                if creds_parser.has_option(section, "region"):
                    profiles[section] = creds_parser.get(section, "region")
                else:
                    profiles.setdefault(section, None)

        return profiles

    def _profile_region(
        self, profile: str | None, invalid_sources: set[str] | None = None
    ) -> str | None:
        if profile is None:
            return None
        return self._discover_aws_profiles(invalid_sources).get(profile)

    # ------------------------------------------------------------------
    # s3-compatible credential dispatch
    # ------------------------------------------------------------------

    def resolve_credentials(
        self, entry: ConnectionEntry
    ) -> tuple[str | None, str | None, str | None]:
        """Return the keys that an s3-compatible entry's credential reference names now."""
        return self._dispatch_s3_credentials(entry)

    def _dispatch_s3_credentials(
        self, entry: ConnectionEntry, invalid_sources: set[str] | None = None
    ) -> tuple[str | None, str | None, str | None]:
        spec = entry.credentials or ""
        if spec.startswith("keychain:"):
            service = spec[len("keychain:") :]
            if self._keychain is None:
                return None, None, None
            token = self._keychain.get(service, "session_token")
            return (
                self._keychain.get(service, "access_key_id"),
                self._keychain.get(service, "secret_access_key"),
                blank_to_none(token),
            )
        if spec.startswith("env:"):
            prefix = spec[len("env:") :]
            return (
                os.environ.get(f"{prefix}ACCESS_KEY_ID"),
                os.environ.get(f"{prefix}SECRET_ACCESS_KEY"),
                blank_to_none(os.environ.get(f"{prefix}SESSION_TOKEN")),
            )
        if spec.startswith("aws-profile:"):
            profile = spec[len("aws-profile:") :]
            return self._read_aws_credentials_profile(profile, invalid_sources)
        if spec == "static":
            return entry.access_key_id, entry.secret_access_key, blank_to_none(entry.session_token)
        # Unknown / empty spec — let the caller deal with missing keys.
        return None, None, None

    def _read_aws_credentials_profile(
        self, profile: str, invalid_sources: set[str] | None = None
    ) -> tuple[str | None, str | None, str | None]:
        if not _is_aws_file(self._aws_credentials_path, "aws-credentials", invalid_sources):
            return None, None, None
        # ``RawConfigParser``, matching botocore. ``ConfigParser`` interpolates
        # at ``.get()`` -- outside ``_read_ini``'s guard -- so a ``%`` in a
        # secret key raised ``InterpolationSyntaxError``, and ``%%`` was
        # silently halved: aws-tui signed with ``ab%cd`` where the AWS CLI
        # used ``ab%%cd``, producing SignatureDoesNotMatch in this app only.
        parser = configparser.RawConfigParser()
        if not _read_ini(parser, self._aws_credentials_path):
            if invalid_sources is not None:
                invalid_sources.add("aws-credentials")
            return None, None, None
        if not parser.has_section(profile):
            return None, None, None
        return (
            parser.get(profile, "aws_access_key_id", fallback=None),
            parser.get(profile, "aws_secret_access_key", fallback=None),
            blank_to_none(parser.get(profile, "aws_session_token", fallback=None)),
        )


__all__ = [
    "SOURCE_AUTO",
    "SOURCE_CONFIG",
    "Connection",
    "ConnectionDiscovery",
    "ConnectionNotFound",
    "ConnectionResolver",
]
