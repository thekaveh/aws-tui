"""TOML-backed configuration store.

Reads and writes ``config.toml`` under the platform-specific aws-tui
config directory. Pure data layer: the store knows nothing about
credential resolution or AWS — it just shuttles :class:`Config` objects
in and out of the file system.

Writes are atomic via tempfile + :func:`os.replace`. A mid-write crash
leaves the original file untouched.
"""

from __future__ import annotations

import contextlib
import difflib
import errno
import importlib
import logging
import math
import os
import stat
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO, Final

import tomli_w

from aws_tui.fsync import fsync_directory as _fsync_directory
from aws_tui.infra.connection_validation import validate_endpoint_url
from aws_tui.infra.paths import config_home
from aws_tui.infra.redaction import safe_endpoint_display
from aws_tui.infra.staging import stage_prefix, sweep_orphaned_stages
from aws_tui.infra.toml_edit import TablePath, edit_toml

#: The two supported connection kinds.
VALID_KINDS: Final[frozenset[str]] = frozenset({"aws", "s3-compatible"})

_ROOT_KEYS: Final = frozenset({"athena", "connections", "defaults", "keybindings"})
_CONNECTION_KEYS: Final = frozenset(
    {
        "access_key_id",
        "credentials",
        "endpoint_url",
        "force_path_style",
        "kind",
        "profile",
        "protected",
        "region",
        "secret_access_key",
        "session_token",
        "verify_tls",
    }
)
_DEFAULTS_KEYS: Final = frozenset({"connection", "theme"})
_ATHENA_KEYS: Final = frozenset({"sql_drafts"})
# Keys that only an s3-compatible connection uses. An aws connection that sets one still
# loads, and aws-tui ignores the key; see docs/connections.md.
_S3_COMPATIBLE_ONLY_KEYS: Final = frozenset(
    {
        "access_key_id",
        "credentials",
        "endpoint_url",
        "force_path_style",
        "secret_access_key",
        "session_token",
        "verify_tls",
    }
)
_logger = logging.getLogger(__name__)
# The value that means the same as leaving the key out. An edit that returns a setting to its
# default writes this, so the line and its comment stay.
_DEFAULT_VALUES: Final[dict[str, object]] = {
    "force_path_style": False,
    "protected": False,
    "sql_drafts": False,
    "theme": "carbon",
    "verify_tls": True,
}
_DEFAULT_LOCK_TIMEOUT: Final[float] = 5.0
_LOCK_POLL_INTERVAL: Final[float] = 0.025


class ConfigError(Exception):
    """Raised when the on-disk config violates the schema or an operation
    references an unknown connection."""


class _ConfigLockTimeout(Exception):
    """Internal signal that a config transaction lock stayed occupied."""


class _ConfigPathLock:
    """Reentrant process-local guard backed by an OS file lock."""

    def __init__(self) -> None:
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._file: BinaryIO | None = None

    def acquire(
        self,
        path: Path,
        timeout: float,
        *,
        directory_fd: int | None = None,
        strict_leaf: bool = False,
    ) -> None:
        started = time.monotonic()
        if not self._thread_lock.acquire(timeout=timeout):
            raise _ConfigLockTimeout
        try:
            if self._depth == 0:
                remaining = max(0.0, timeout - (time.monotonic() - started))
                if strict_leaf:
                    self._file = _acquire_os_file_lock(
                        path, remaining, directory_fd=directory_fd, strict_leaf=True
                    )
                else:
                    self._file = (
                        _acquire_os_file_lock(path, remaining)
                        if directory_fd is None
                        else _acquire_os_file_lock(path, remaining, directory_fd=directory_fd)
                    )
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        self._depth -= 1
        try:
            if self._depth == 0 and self._file is not None:
                _release_os_file_lock(self._file)
                self._file = None
        finally:
            self._thread_lock.release()

    def acquired_parent(self, path: Path, *, directory_fd: int | None) -> os.stat_result:
        """Prove the registered parent currently contains our actual lock."""
        assert self._file is not None
        before = os.fstat(directory_fd) if directory_fd is not None else path.parent.stat()
        entry = os.stat(
            path.name if directory_fd is not None else path,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        after = os.fstat(directory_fd) if directory_fd is not None else path.parent.stat()
        held = os.fstat(self._file.fileno())
        if (
            (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
            or not stat.S_ISREG(entry.st_mode)
            or (entry.st_dev, entry.st_ino) != (held.st_dev, held.st_ino)
        ):
            raise OSError(errno.EIO, "config transaction lock location changed")
        return before

    def abandon_after_fork(self) -> None:
        """Drop this process's inherited descriptor without unlocking it."""
        if self._file is not None:
            self._file.close()
        self._file = None
        self._depth = 0


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path | tuple[int, int, str], _ConfigPathLock] = {}
_PATH_LOCKS_PID = os.getpid()


def _config_path_lock(
    path: Path, *, directory_fd: int | None = None, strict_leaf: bool = False
) -> _ConfigPathLock:
    global _PATH_LOCKS_GUARD, _PATH_LOCKS, _PATH_LOCKS_PID

    current_pid = os.getpid()
    if current_pid != _PATH_LOCKS_PID:
        for inherited_lock in _PATH_LOCKS.values():
            inherited_lock.abandon_after_fork()
        _PATH_LOCKS_GUARD = threading.Lock()
        _PATH_LOCKS = {}
        _PATH_LOCKS_PID = current_pid
    canonical: Path | tuple[int, int, str]
    if directory_fd is None:
        resolved = path.absolute() if strict_leaf else path.resolve(strict=False)
        try:
            parent = resolved.parent.stat()
        except FileNotFoundError:
            canonical = resolved
        else:
            canonical = (parent.st_dev, parent.st_ino, resolved.name)
    else:
        parent = os.fstat(directory_fd)
        canonical = (parent.st_dev, parent.st_ino, path.name)
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(canonical, _ConfigPathLock())


def _strict_lock_entry(path: Path, directory_fd: int | None) -> os.stat_result | None:
    try:
        entry = os.stat(
            path.name if directory_fd is not None else path,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(entry.st_mode)
        or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or entry.st_nlink != 1
    ):
        raise OSError(errno.EINVAL, "config transaction lock is aliased or not regular")
    return entry


def _acquire_os_file_lock(
    path: Path,
    timeout: float,
    *,
    directory_fd: int | None = None,
    strict_leaf: bool = False,
) -> BinaryIO:
    parent_before = None
    expected_entry = None
    if strict_leaf:
        parent_before = os.fstat(directory_fd) if directory_fd is not None else path.parent.lstat()
        if (
            not stat.S_ISDIR(parent_before.st_mode)
            or getattr(parent_before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError(errno.EINVAL, "config transaction lock parent is aliased")
        expected_entry = _strict_lock_entry(path, directory_fd)
    if directory_fd is None and not strict_leaf:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError, NotImplementedError):
            path.parent.chmod(0o700)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    if directory_fd is not None or strict_leaf:
        flags |= getattr(os, "O_NONBLOCK", 0)
    if strict_leaf:
        leaf = path.name if directory_fd is not None else path
        try:
            fd = os.open(leaf, flags | os.O_EXCL, 0o600, dir_fd=directory_fd)
        except FileExistsError:
            if expected_entry is None:
                # A concurrent first creator may legitimately win EXCL. Bind
                # the existing-file open to that validated winner, not any
                # replacement arriving between this read and the open.
                expected_entry = _strict_lock_entry(path, directory_fd)
                if expected_entry is None:
                    raise OSError(errno.EIO, "config transaction lock location changed") from None
            fd = os.open(leaf, flags & ~os.O_CREAT, dir_fd=directory_fd)
    elif directory_fd is None:
        fd = os.open(path, flags, 0o600)
    else:
        try:
            # Atomic first creation has one winner. Some openat implementations
            # return ENOENT when nonexclusive O_CREAT races another creator;
            # explicitly opening the winner avoids that race without relaxing
            # NOFOLLOW or retrying arbitrary acquisition failures.
            fd = os.open(path.name, flags | os.O_EXCL, 0o600, dir_fd=directory_fd)
        except FileExistsError:
            fd = os.open(path.name, flags & ~os.O_CREAT, dir_fd=directory_fd)
    try:
        if strict_leaf:
            entry = _strict_lock_entry(path, directory_fd)
            held = os.fstat(fd)
            parent_after = (
                os.fstat(directory_fd) if directory_fd is not None else path.parent.lstat()
            )
            assert parent_before is not None
            if (
                entry is None
                or (entry.st_dev, entry.st_ino) != (held.st_dev, held.st_ino)
                or (
                    expected_entry is not None
                    and (expected_entry.st_dev, expected_entry.st_ino) != (held.st_dev, held.st_ino)
                )
                or not stat.S_ISREG(held.st_mode)
                or held.st_nlink != 1
                or (parent_before.st_dev, parent_before.st_ino)
                != (parent_after.st_dev, parent_after.st_ino)
                or not stat.S_ISDIR(parent_after.st_mode)
                or getattr(parent_after, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise OSError(errno.EIO, "config transaction lock location changed")
        if directory_fd is not None and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "config transaction lock is not a regular file")
        with contextlib.suppress(OSError, NotImplementedError):
            if directory_fd is None and not strict_leaf:
                path.chmod(0o600)
            elif hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        file = os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    try:
        if os.fstat(fd).st_size == 0:
            file.write(b"\0")
        deadline = time.monotonic() + timeout
        while True:
            try:
                _try_os_file_lock(file)
                return file
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    raise _ConfigLockTimeout from exc
                time.sleep(min(_LOCK_POLL_INTERVAL, max(0.0, deadline - time.monotonic())))
    except BaseException:
        file.close()
        raise


def _try_os_file_lock(file: BinaryIO) -> None:
    file.seek(0)
    if os.name == "nt":
        msvcrt = importlib.import_module("msvcrt")
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        return

    import fcntl

    fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_file_lock(file: BinaryIO) -> None:
    try:
        file.seek(0)
        if os.name == "nt":
            msvcrt = importlib.import_module("msvcrt")
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_UN)
    finally:
        file.close()


@dataclass(frozen=True, slots=True, repr=False)
class ConnectionEntry:
    """A single ``[connections.<name>]`` block from the config file.

    The ``name`` field is the section name (the key in
    :attr:`Config.connections`); it is duplicated here for ergonomic
    iteration.
    """

    name: str
    kind: str
    profile: str | None = None
    region: str | None = None
    endpoint_url: str | None = None
    credentials: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None
    force_path_style: bool = False
    verify_tls: bool = True
    protected: bool = False

    def __repr__(self) -> str:
        masked_id = "***" if self.access_key_id else None
        masked_secret = "***" if self.secret_access_key else None
        masked_token = "***" if self.session_token else None
        return (
            f"ConnectionEntry(name={self.name!r}, kind={self.kind!r}, "
            f"profile={self.profile!r}, region={self.region!r}, "
            f"endpoint_url={safe_endpoint_display(self.endpoint_url)!r}, "
            f"credentials={self.credentials!r}, "
            f"access_key_id={masked_id!r}, secret_access_key={masked_secret!r}, "
            f"session_token={masked_token!r}, "
            f"force_path_style={self.force_path_style!r}, verify_tls={self.verify_tls!r})"
        )


@dataclass(frozen=True, slots=True)
class Defaults:
    """The ``[defaults]`` section."""

    connection: str | None = None
    theme: str = "carbon"


@dataclass(frozen=True, slots=True)
class Keybindings:
    """The ``[keybindings]`` section.

    Each value is either a single keystroke string (``"c"``) or a list of
    keystrokes (``["c", "y"]``). Resolution semantics are
    :class:`~aws_tui.infra.keymap_store.KeymapStore`'s problem.
    """

    bindings: dict[str, str | list[str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Config:
    """Top-level on-disk configuration."""

    connections: dict[str, ConnectionEntry]
    defaults: Defaults
    keybindings: Keybindings
    athena_sql_drafts: bool = False


def _default_path() -> Path:
    return config_home() / "config.toml"


class ConfigStore:
    """Read/write API around the TOML config file.

    When constructed with ``read_only=True`` (demo mode), all write
    operations (:meth:`save`, :meth:`add_connection`,
    :meth:`update_connection`, :meth:`remove_connection`,
    :meth:`set_default_connection`) are silent no-ops.  Reads
    (:meth:`load`) still function normally.
    """

    def __init__(
        self,
        *,
        path: Path | None = None,
        read_only: bool = False,
        lock_timeout: float = _DEFAULT_LOCK_TIMEOUT,
    ) -> None:
        if not math.isfinite(lock_timeout) or lock_timeout < 0:
            raise ValueError("lock_timeout must be a finite non-negative value")
        self._path: Path = path if path is not None else _default_path()
        self._read_only = read_only
        self._lock_timeout = lock_timeout

    @property
    def path(self) -> Path:
        return self._path

    @property
    def read_only(self) -> bool:
        """True when the store is in demo/read-only mode."""
        return self._read_only

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def load(self) -> Config:
        """Return the current on-disk config, or an empty one if absent."""
        if not self._path.is_file():
            return Config(
                connections={},
                defaults=Defaults(),
                keybindings=Keybindings(),
            )
        if not self._read_only:
            self._harden_existing_path()
        try:
            with self._path.open("rb") as fh:
                raw = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"config.toml is not valid TOML: {exc}") from exc
        return self._parse(raw)

    def _harden_existing_path(self) -> None:
        """Best-effort owner-only permissions for manually-created configs."""
        with contextlib.suppress(OSError, NotImplementedError):
            self._path.parent.chmod(0o700)
        with contextlib.suppress(OSError, NotImplementedError):
            self._path.chmod(0o600)

    @staticmethod
    def _parse(raw: dict[str, Any]) -> Config:
        _refuse_unknown_keys(raw, _ROOT_KEYS)
        connections: dict[str, ConnectionEntry] = {}
        raw_conns = raw.get("connections", {})
        if not isinstance(raw_conns, dict):
            raise ConfigError("[connections] must be a table")
        for name, body in raw_conns.items():
            if not isinstance(body, dict):
                raise ConfigError(f"[connections.{name}] must be a table")
            _refuse_unknown_keys(body, _CONNECTION_KEYS, table=f"connections.{name}")
            kind = body.get("kind")
            if not isinstance(kind, str) or kind not in VALID_KINDS:
                raise ConfigError(
                    f"[connections.{name}] has invalid kind {kind!r}; "
                    f"expected one of {sorted(VALID_KINDS)}"
                )
            entry = ConnectionEntry(
                name=name,
                kind=kind,
                profile=_optional_str_field(body, field="profile", table=f"connections.{name}"),
                region=_optional_str_field(body, field="region", table=f"connections.{name}"),
                endpoint_url=_optional_str_field(
                    body, field="endpoint_url", table=f"connections.{name}"
                ),
                credentials=_optional_str_field(
                    body, field="credentials", table=f"connections.{name}"
                ),
                access_key_id=_optional_str_field(
                    body, field="access_key_id", table=f"connections.{name}"
                ),
                secret_access_key=_optional_str_field(
                    body, field="secret_access_key", table=f"connections.{name}"
                ),
                session_token=_optional_str_field(
                    body, field="session_token", table=f"connections.{name}"
                ),
                force_path_style=_bool_field(
                    body,
                    field="force_path_style",
                    default=False,
                    table=f"connections.{name}",
                ),
                protected=_bool_field(
                    body, field="protected", default=False, table=f"connections.{name}"
                ),
                verify_tls=_bool_field(
                    body,
                    field="verify_tls",
                    default=True,
                    table=f"connections.{name}",
                ),
            )
            _validate_connection_entry(entry, written_keys=frozenset(body))
            connections[name] = entry

        raw_defaults = raw.get("defaults", {})
        if not isinstance(raw_defaults, dict):
            raise ConfigError("[defaults] must be a table")
        _refuse_unknown_keys(raw_defaults, _DEFAULTS_KEYS, table="defaults")
        default_connection = _optional_str_field(
            raw_defaults,
            field="connection",
            table="defaults",
        )
        default_theme = _optional_str_field(
            raw_defaults,
            field="theme",
            table="defaults",
        )
        defaults = Defaults(
            connection=default_connection,
            theme=default_theme or "carbon",
        )

        raw_kb = raw.get("keybindings", {})
        if not isinstance(raw_kb, dict):
            raise ConfigError("[keybindings] must be a table")
        kb_bindings: dict[str, str | list[str]] = {}
        for action, keys in raw_kb.items():
            if isinstance(keys, str):
                kb_bindings[action] = keys
            elif isinstance(keys, list) and all(isinstance(k, str) for k in keys):
                kb_bindings[action] = list(keys)
            else:
                raise ConfigError(f"[keybindings].{action} must be a string or list of strings")
        keybindings = Keybindings(bindings=kb_bindings)

        raw_athena = raw.get("athena", {})
        if type(raw_athena) is not dict:
            raise ConfigError("[athena] must be a table")
        _refuse_unknown_keys(raw_athena, _ATHENA_KEYS, table="athena")
        sql_drafts = raw_athena.get("sql_drafts", False)
        if type(sql_drafts) is not bool:
            raise ConfigError("[athena].sql_drafts must be a boolean")

        return Config(
            athena_sql_drafts=sql_drafts,
            connections=connections,
            defaults=defaults,
            keybindings=keybindings,
        )

    # ------------------------------------------------------------------
    # Write (atomic)
    # ------------------------------------------------------------------

    @contextmanager
    def transaction(
        self, *, directory_fd: int | None = None, strict_leaf: bool = False
    ) -> Iterator[None]:
        """Serialize a complete config-related transaction across processes.

        A caller holding a POSIX parent directory may bind lock acquisition to
        that descriptor; no pathname-based mkdir or chmod occurs in that mode.
        The caller retains descriptor ownership until this context exits.
        Strict leaf mode additionally refuses aliases and verifies the opened
        lock identity before permission changes or lock initialization.
        """
        if self._read_only:
            yield
            return

        lock_path = self._path.with_name(f".{self._path.name}.lock")
        try:
            if strict_leaf:
                _strict_lock_entry(lock_path, directory_fd)
            if directory_fd is not None:
                try:
                    existing = os.stat(lock_path.name, dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISREG(existing.st_mode):
                        raise OSError(errno.EINVAL, "config transaction lock is not a regular file")
            acquisition_path = (
                lock_path.resolve(strict=False)
                if directory_fd is None and not strict_leaf
                else lock_path
            )
            lock = _config_path_lock(
                acquisition_path, directory_fd=directory_fd, strict_leaf=strict_leaf
            )
            if strict_leaf:
                lock.acquire(
                    acquisition_path,
                    self._lock_timeout,
                    directory_fd=directory_fd,
                    strict_leaf=True,
                )
            elif directory_fd is None:
                lock.acquire(acquisition_path, self._lock_timeout)
            else:
                lock.acquire(acquisition_path, self._lock_timeout, directory_fd=directory_fd)
        except _ConfigLockTimeout as exc:
            raise ConfigError(
                f"timed out after {self._lock_timeout:g}s waiting for the config "
                f"transaction lock at {lock_path}; another aws-tui process may be "
                "updating settings, so retry after it finishes"
            ) from exc
        except OSError as exc:
            raise ConfigError(
                f"unable to acquire config transaction lock at {lock_path}: {exc}"
            ) from exc
        try:
            # A pathname-mode acquisition can create a previously missing
            # parent. Register its now-known physical identity before nested
            # transactions so FD and pathname modes share the same RLock.
            try:
                parent = lock.acquired_parent(acquisition_path, directory_fd=directory_fd)
            except OSError as exc:
                raise ConfigError("config transaction lock location changed; retry") from exc
            with _PATH_LOCKS_GUARD:
                _PATH_LOCKS[(parent.st_dev, parent.st_ino, acquisition_path.name)] = lock
            yield
        finally:
            lock.release()

    def save(self, config: Config) -> None:
        """Atomically write the given config to disk.

        Writes to a tempfile in the same directory as the target, then
        :func:`os.replace`-es it into place. If anything goes wrong the
        original file (if any) is left untouched.

        In read-only mode (``self.read_only is True``) this is a silent
        no-op so that demo mode cannot accidentally mutate the user's real
        ``config.toml``.
        """
        if self._read_only:
            return
        with self.transaction():
            self._save_unlocked(config)

    def _save_unlocked(self, config: Config) -> None:
        """Write ``config`` while the caller owns the transaction lock."""
        for entry in config.connections.values():
            _validate_connection_entry(entry)

        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Defense-in-depth: the config.toml file itself is created with
        # mode 0o600 by tempfile.mkstemp, but the parent directory
        # inherits the user's umask (typically 0o755) which leaks the
        # directory listing to other local users on shared systems.
        # Credentials in the file are protected; tightening the parent
        # to 0o700 keeps the existence of the config private too. The
        # chmod is idempotent and best-effort — a failure (e.g.
        # filesystem doesn't support permission bits, like FAT) is
        # surfaced via logs upstream but is not fatal to the save.
        # A symlinked config is a link into a dotfiles repository: write the real file, so the
        # link is kept instead of being replaced by a regular file.
        with contextlib.suppress(OSError, NotImplementedError):
            self._path.parent.chmod(0o700)
        target = self._path.resolve()
        payload = self._render(config)

        # Same-directory temp ensures os.replace is a true atomic rename.
        sweep_orphaned_stages(target.parent, ".config-", ".toml.tmp")
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=stage_prefix(".config-"),
            suffix=".toml.tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            try:
                file = os.fdopen(tmp_fd, "wb")
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(tmp_fd)
                raise
            with file as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            # Path.replace delegates to os.replace, so test patches on
            # `os.replace` still flow through here.
            tmp_path.replace(target)
            _fsync_directory(target.parent)
        except BaseException:
            # Catching BaseException (rather than Exception) is
            # intentional: KeyboardInterrupt and SystemExit must also
            # trigger tempfile cleanup before we re-raise, otherwise a
            # Ctrl-C mid-write leaves a stray ``.config-<pid>-XXXX.toml.tmp``
            # on disk. We always re-raise — this is cleanup-then-propagate,
            # not error swallowing.
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()
            raise

    def _render(self, config: Config) -> bytes:
        """Return the new file content, keeping the user's comments and layout where possible."""
        try:
            text = self._path.read_bytes().decode("utf-8")
            current = self._parse(tomllib.loads(text))
            edited = edit_toml(text, _tables(current), _tables(config), _DEFAULT_VALUES)
            if self._parse(tomllib.loads(edited)) == config:
                return edited.encode("utf-8")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ConfigError):
            # No file yet, or one that cannot be edited in place: write it from scratch.
            pass
        return tomli_w.dumps(self._serialize(config)).encode("utf-8")

    @staticmethod
    def _serialize(config: Config) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if config.connections:
            conns: dict[str, dict[str, Any]] = {}
            for name, entry in config.connections.items():
                body: dict[str, Any] = {"kind": entry.kind}
                # Only emit non-None / non-default fields to keep the file tidy.
                if entry.profile is not None:
                    body["profile"] = entry.profile
                if entry.region is not None:
                    body["region"] = entry.region
                if entry.endpoint_url is not None:
                    body["endpoint_url"] = entry.endpoint_url
                if entry.credentials is not None:
                    body["credentials"] = entry.credentials
                if entry.access_key_id is not None:
                    body["access_key_id"] = entry.access_key_id
                if entry.secret_access_key is not None:
                    body["secret_access_key"] = entry.secret_access_key
                if entry.session_token is not None:
                    body["session_token"] = entry.session_token
                if entry.force_path_style:
                    body["force_path_style"] = True
                if entry.protected:
                    body["protected"] = True
                if not entry.verify_tls:
                    body["verify_tls"] = False
                conns[name] = body
            out["connections"] = conns

        defaults_body: dict[str, Any] = {}
        if config.defaults.connection is not None:
            defaults_body["connection"] = config.defaults.connection
        if config.defaults.theme != "carbon":
            defaults_body["theme"] = config.defaults.theme
        # Always emit defaults table for clarity even if empty? We skip it
        # when empty so a round-trip on a brand-new file remains tidy.
        if defaults_body:
            out["defaults"] = defaults_body

        if config.keybindings.bindings:
            out["keybindings"] = dict(config.keybindings.bindings)

        if config.athena_sql_drafts:
            out["athena"] = {"sql_drafts": True}

        return out

    # ------------------------------------------------------------------
    # Mutators
    # ------------------------------------------------------------------

    def _mutate(self, fn: Callable[[Config], Config]) -> None:
        """Load → transform → save in one atomic-looking helper.

        The four mutators below previously duplicated the same
        ``cfg = self.load(); self.save(Config(...))`` framing. Extracting
        the framing keeps the validation + transformation logic in each
        mutator while pruning the boilerplate.
        """
        if self._read_only:
            return
        with self.transaction():
            self._save_unlocked(fn(self.load()))

    def add_connection(self, entry: ConnectionEntry) -> None:
        """Insert or overwrite ``entry`` and persist."""
        if entry.kind not in VALID_KINDS:
            raise ConfigError(f"connection {entry.name!r} has invalid kind {entry.kind!r}")

        def _apply(cfg: Config) -> Config:
            return replace(cfg, connections={**cfg.connections, entry.name: entry})

        self._mutate(_apply)

    def update_connection(self, name: str, entry: ConnectionEntry) -> None:
        """Atomic in-place update of an existing connection.

        Raises ``KeyError`` if no connection with that name exists.
        Raises ``ValueError`` if ``entry.name != name`` (renaming is
        not supported; the field is read-only on edit in the UI).
        """
        if entry.name != name:
            raise ValueError(
                f"connection cannot be renamed in place: old={name!r}, new={entry.name!r}"
            )
        if entry.kind not in VALID_KINDS:
            raise ConfigError(f"connection {entry.name!r} has invalid kind {entry.kind!r}")

        def _apply(cfg: Config) -> Config:
            if name not in cfg.connections:
                raise KeyError(name)
            return replace(cfg, connections={**cfg.connections, name: entry})

        self._mutate(_apply)

    def remove_connection(self, name: str) -> None:
        """Atomic removal of a connection.

        Raises ``ConfigError`` if no connection with that name exists.
        If the removed connection was the default, ``defaults.connection``
        is cleared to ``None``.
        """

        def _apply(cfg: Config) -> Config:
            if name not in cfg.connections:
                raise ConfigError(f"unknown connection: {name!r}")
            new_conns = {k: v for k, v in cfg.connections.items() if k != name}
            new_defaults = (
                Defaults(connection=None, theme=cfg.defaults.theme)
                if cfg.defaults.connection == name
                else cfg.defaults
            )
            return replace(cfg, connections=new_conns, defaults=new_defaults)

        self._mutate(_apply)

    def set_default_connection(self, name: str) -> None:
        """Mark ``name`` as the default connection. Must exist."""

        def _apply(cfg: Config) -> Config:
            if name not in cfg.connections:
                raise ConfigError(f"unknown connection: {name!r}")
            return replace(cfg, defaults=replace(cfg.defaults, connection=name))

        self._mutate(_apply)

    def set_athena_sql_drafts(self, enabled: bool) -> None:
        """Persist the opt-in preference without changing other configuration."""
        if type(enabled) is not bool:
            raise ConfigError("[athena].sql_drafts must be a boolean")
        self._mutate(lambda cfg: replace(cfg, athena_sql_drafts=enabled))


def _refuse_unknown_keys(
    body: dict[str, Any], known: frozenset[str], *, table: str | None = None
) -> None:
    """Refuse a key that nothing reads, so a misspelled setting cannot pass as a working one."""
    unknown = next((key for key in body if key not in known), None)
    if unknown is None:
        return
    where = f"[{table}] has an unknown key" if table else "config.toml has an unknown table or key"
    close = difflib.get_close_matches(unknown, sorted(known), n=1)
    hint = f"did you mean {close[0]!r}?" if close else f"expected one of {', '.join(sorted(known))}"
    raise ConfigError(f"{where} {unknown!r}; {hint}")


def _tables(config: Config) -> dict[TablePath, dict[str, Any]]:
    """Return the serialized config as one mapping per ``[table]`` of the file."""
    raw = ConfigStore._serialize(config)
    tables: dict[TablePath, dict[str, Any]] = {
        ("connections", name): body for name, body in raw.pop("connections", {}).items()
    }
    # Only a connection can be removed. The other tables stay, empty if need be.
    tables.update({(name,): raw.get(name, {}) for name in ("defaults", "keybindings", "athena")})
    return tables


def _bool_field(body: dict[str, Any], *, field: str, default: bool, table: str) -> bool:
    value = body.get(field, default)
    if isinstance(value, bool):
        return value
    raise ConfigError(f"[{table}].{field} must be a boolean")


def _optional_str_field(body: dict[str, Any], *, field: str, table: str) -> str | None:
    value = body.get(field)
    if value is None or isinstance(value, str):
        return value
    raise ConfigError(f"[{table}].{field} must be a string")


def _validate_connection_entry(
    entry: ConnectionEntry, *, written_keys: frozenset[str] | None = None
) -> None:
    if entry.kind not in VALID_KINDS:
        raise ConfigError(f"connection {entry.name!r} has invalid kind {entry.kind!r}")
    if entry.kind != "s3-compatible":
        _warn_ignored_s3_keys(entry, written_keys)
        return

    endpoint_error = validate_endpoint_url(entry.endpoint_url or "")
    if endpoint_error is not None:
        raise ConfigError(f"connection {entry.name!r} endpoint_url {endpoint_error}")

    spec = entry.credentials or ""
    if spec == "static":
        if not (entry.access_key_id or "").strip() or not (entry.secret_access_key or "").strip():
            raise ConfigError(
                f"connection {entry.name!r} uses static credentials; set nonblank values "
                "for both of these keys: access_key_id, secret_access_key"
            )
        return
    for prefix in ("keychain:", "env:", "aws-profile:"):
        if spec.startswith(prefix) and spec[len(prefix) :].strip():
            return
    raise ConfigError(
        f"connection {entry.name!r} has unsupported credentials; use static or a nonblank "
        "keychain:, env:, or aws-profile: reference"
    )


def _warn_ignored_s3_keys(entry: ConnectionEntry, written_keys: frozenset[str] | None) -> None:
    """Log, by name, the S3-compatible-only keys that an aws connection sets. No value is logged.

    The loader passes the keys the file wrote, because a parsed default such as
    ``verify_tls = true`` cannot be told apart from a written one. An entry built in code
    has no such record, so its values decide.
    """
    keys = _entry_s3_only_keys(entry) if written_keys is None else written_keys
    ignored = sorted(set(keys) & _S3_COMPATIBLE_ONLY_KEYS)
    if ignored:
        _logger.warning(
            "connection %r has kind 'aws', which ignores these S3-compatible-only keys: %s; "
            "use kind 's3-compatible' to use them",
            entry.name,
            ", ".join(ignored),
        )


def _entry_s3_only_keys(entry: ConnectionEntry) -> frozenset[str]:
    keys = {
        key
        for key in (
            "access_key_id",
            "credentials",
            "endpoint_url",
            "secret_access_key",
            "session_token",
        )
        if getattr(entry, key) is not None
    }
    if entry.force_path_style:
        keys.add("force_path_style")
    if not entry.verify_tls:
        keys.add("verify_tls")
    return frozenset(keys)


__all__ = [
    "VALID_KINDS",
    "Config",
    "ConfigError",
    "ConfigStore",
    "ConnectionEntry",
    "Defaults",
    "Keybindings",
]
