"""S3ConnectionsVM — CRUD over kind='s3-compatible' connections."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

import anyio
from vmx import ComponentVM, Dispatcher, Message, MessageHub

from aws_tui.infra.config_store import ConfigError, ConfigStore, ConnectionEntry
from aws_tui.infra.connection_resolver import (
    Connection,
    ConnectionNotFound,
    ConnectionResolver,
    blank_to_none,
)
from aws_tui.infra.keychain import (
    KeychainBackend,
    app_keychain_revision_service,
    app_keychain_service,
)
from aws_tui.vm.messages import ConnectionListChangedMessage
from aws_tui.vm.settings._owned_write import write_then_publish
from aws_tui.vm.settings.s3_compat_form import S3CompatForm


def entry_from_s3_form(form: S3CompatForm) -> ConnectionEntry:
    """Convert a filled :class:`S3CompatForm` to a normalized config entry."""
    return ConnectionEntry(
        name=form.name.strip(),
        kind="s3-compatible",
        region=form.region.strip(),
        endpoint_url=form.endpoint_url.strip(),
        credentials="static",
        access_key_id=form.access_key_id.strip(),
        secret_access_key=form.secret_access_key.strip(),
        session_token=blank_to_none(form.session_token),
        force_path_style=form.force_path_style,
        verify_tls=form.verify_tls,
    )


class S3ConnectionsVM(ComponentVM):
    """List + CRUD over the s3-compatible subset of TOML connections.

    The CRUD verbs (``add`` / ``update`` / ``remove``) validate, persist
    via :class:`ConfigStore`, then publish a
    :class:`ConnectionListChangedMessage` on the hub. Subscribers
    (``SettingsVM``, ``NavMenuVM``, ``AwsTuiApp``) react to the
    message; this VM never tells them directly.
    """

    def __init__(
        self,
        *,
        resolver: ConnectionResolver,
        config_store: ConfigStore,
        keychain: KeychainBackend | None = None,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
    ) -> None:
        super().__init__(name="s3_connections", hint="", hub=hub, dispatcher=dispatcher)
        self._resolver: ConnectionResolver = resolver
        self._config_store: ConfigStore = config_store
        self._keychain = keychain

    # ── Read ───────────────────────────────────────────────────────────────

    @property
    def dispatcher(self) -> Dispatcher:
        return self._dispatcher

    @property
    def connections(self) -> tuple[Connection, ...]:
        """All s3-compatible connections, in resolver order.

        Re-derived from the resolver each call — the resolver has no
        cache, so a recent CRUD is reflected immediately.
        """
        return tuple(c for c in self._resolver.list() if c.kind == "s3-compatible")

    @property
    def connection_metadata(self) -> tuple[Connection, ...]:
        """Fresh S3-compatible row metadata, without credential resolution."""
        return tuple(c for c in self._resolver.list_metadata() if c.kind == "s3-compatible")

    @property
    def names(self) -> frozenset[str]:
        return frozenset(c.name for c in self.connection_metadata)

    # ── Write ──────────────────────────────────────────────────────────────

    def add(self, entry: ConnectionEntry) -> None:
        """Validate uniqueness, persist via ConfigStore, publish 'added'."""
        self._add_blocking(entry)
        self._hub.send(ConnectionListChangedMessage(names=(entry.name,), change="added"))

    async def add_async(self, entry: ConnectionEntry) -> None:
        """:meth:`add` with the blocking half moved off the event loop.

        The persistence step reaches the OS keyring and takes an OS file lock on
        ``config.toml``, polling with ``time.sleep`` while it waits. Both are
        unbounded: a locked macOS Keychain shows a system prompt, and a stalled
        Linux D-Bus never answers. Running that on the event loop froze the whole
        TUI -- no repaint, no key handling, and no progress on in-flight
        transfers, which share the loop. The publish stays on the loop, because
        hub subscribers are view models bound to it. A cancelled caller still
        publishes a write that landed, then sees the cancellation.
        """
        await write_then_publish(
            partial(self._add_blocking, entry),
            lambda _: self._hub.send(
                ConnectionListChangedMessage(names=(entry.name,), change="added")
            ),
        )

    def _add_blocking(self, entry: ConnectionEntry) -> None:
        self._ensure_writable()
        with self._config_store.transaction():
            current = self._config_store.load()
            # Metadata only: the name check must not read other sources' secrets.
            if entry.name in current.connections or entry.name in {
                c.name for c in self._resolver.list_metadata()
            }:
                raise ValueError(f"connection {entry.name!r} already exists")
            service = app_keychain_service(entry.name)
            self._ensure_credential_service_available(entry, service)
            old_secrets = self._read_keychain_service(service)
            try:
                persisted = self._persist_credentials(entry, service=service)
                self._config_store.add_connection(persisted)
            except BaseException as exc:
                rollback_errors = self._restore_keychain_service(service, old_secrets)
                if rollback_errors:
                    raise _rollback_failure("add connection", exc, rollback_errors) from exc
                raise

    def update(self, name: str, entry: ConnectionEntry) -> None:
        """Validate rename-disallowed, persist, publish 'updated'."""
        self._update_blocking(name, entry)
        self._hub.send(ConnectionListChangedMessage(names=(name,), change="updated"))

    async def update_async(self, name: str, entry: ConnectionEntry) -> None:
        """:meth:`update` with the blocking half moved off the event loop."""
        await write_then_publish(
            partial(self._update_blocking, name, entry),
            lambda _: self._hub.send(ConnectionListChangedMessage(names=(name,), change="updated")),
        )

    def _update_blocking(self, name: str, entry: ConnectionEntry) -> None:
        self._ensure_writable()
        if entry.name != name:
            raise ValueError(
                f"connection cannot be renamed in place: old={name!r}, new={entry.name!r}"
            )
        with self._config_store.transaction():
            old_entry = self._config_store.load().connections.get(name)
            if old_entry is not None:
                entry = replace(entry, protected=old_entry.protected)
                entry = self._keep_unchanged_external_reference(old_entry, entry)
            old_secrets = self._read_keychain_credentials(old_entry)
            staged_service = self._next_revision_service(name, old_entry)
            self._ensure_credential_service_available(entry, staged_service)
            try:
                persisted = self._persist_credentials(entry, service=staged_service)
                self._config_store.update_connection(name, persisted)
            except BaseException as exc:
                rollback_errors = (
                    self._discard_keychain_service(staged_service)
                    if self._writes_keychain(entry)
                    else []
                )
                if rollback_errors:
                    raise _rollback_failure("update connection", exc, rollback_errors) from exc
                raise
            try:
                self._delete_keychain_credentials(old_entry)
            except BaseException as exc:
                try:
                    if old_entry is not None:
                        self._config_store.update_connection(name, old_entry)
                except Exception as rollback_exc:
                    rollback_errors = [rollback_exc]
                    config_restored = False
                else:
                    rollback_errors = []
                    config_restored = True
                rollback_errors.extend(
                    self._restore_keychain_service(self._service_from_entry(old_entry), old_secrets)
                )
                if config_restored and self._writes_keychain(entry):
                    rollback_errors.extend(self._discard_keychain_service(staged_service))
                if rollback_errors:
                    raise _rollback_failure("update connection", exc, rollback_errors) from exc
                raise

    def remove(self, name: str) -> None:
        """Persist removal, publish 'deleted'."""
        self._remove_blocking(name)
        self._hub.send(ConnectionListChangedMessage(names=(name,), change="deleted"))

    async def remove_async(self, name: str) -> None:
        """:meth:`remove` with the blocking half moved off the event loop."""
        await write_then_publish(
            partial(self._remove_blocking, name),
            lambda _: self._hub.send(ConnectionListChangedMessage(names=(name,), change="deleted")),
        )

    def _remove_blocking(self, name: str) -> None:
        self._ensure_writable()
        with self._config_store.transaction():
            old_entry = self._config_store.load().connections.get(name)
            old_secrets = self._read_keychain_credentials(old_entry)
            self._config_store.remove_connection(name)
            try:
                self._delete_keychain_credentials(old_entry)
            except BaseException as exc:
                rollback_errors: list[Exception] = []
                if old_entry is not None:
                    try:
                        self._config_store.add_connection(old_entry)
                    except Exception as rollback_exc:
                        rollback_errors.append(rollback_exc)
                rollback_errors.extend(
                    self._restore_keychain_service(self._service_from_entry(old_entry), old_secrets)
                )
                if rollback_errors:
                    raise _rollback_failure("remove connection", exc, rollback_errors) from exc
                raise

    # ── Form helpers ───────────────────────────────────────────────────────

    def find_by_name(self, name: str) -> Connection | None:
        """Look up a connection by name; returns None if not found."""
        try:
            connection = self._resolver.resolve_selected(name)
        except ConnectionNotFound:
            return None
        return connection if connection.kind == "s3-compatible" else None

    async def find_by_name_async(self, name: str) -> Connection | None:
        """Resolve only the selected connection away from the UI event loop."""
        return await anyio.to_thread.run_sync(partial(self.find_by_name, name))

    def entry_from_form(self, form: S3CompatForm) -> ConnectionEntry:
        """Convert a filled :class:`S3CompatForm` to a :class:`ConnectionEntry`.

        Keeps infra types out of the UI layer.
        """
        return entry_from_s3_form(form)

    def _writes_keychain(self, entry: ConnectionEntry) -> bool:
        """Whether saving ``entry`` writes its keys to a keychain revision slot.

        A kept ``env:`` or ``aws-profile:`` reference writes nothing, so its
        rollback must not discard a slot that another connection may use.
        """
        return (
            self._keychain is not None
            and entry.kind == "s3-compatible"
            and entry.credentials == "static"
        )

    def _keep_unchanged_external_reference(
        self, old_entry: ConnectionEntry, entry: ConnectionEntry
    ) -> ConnectionEntry:
        """Keep an ``env:`` or ``aws-profile:`` reference whose keys were not edited.

        The edit form shows the keys that the reference resolves to. Saving them
        unchanged must not copy them into the keychain: the user keeps them in
        the environment or an AWS profile, and a later rotation there must apply.
        Keys that the user changed are saved like any other edit.
        """
        spec = old_entry.credentials or ""
        if old_entry.kind != "s3-compatible" or not spec.startswith(("env:", "aws-profile:")):
            return entry
        try:
            current = self._resolver.resolve_credentials(old_entry)
        except Exception:
            return entry
        submitted = (entry.access_key_id, entry.secret_access_key, entry.session_token)
        if tuple(_normalized_secret(v) for v in submitted) != tuple(
            _normalized_secret(v) for v in current
        ):
            return entry
        return replace(
            entry,
            credentials=spec,
            access_key_id=None,
            secret_access_key=None,
            session_token=None,
        )

    def _persist_credentials(
        self, entry: ConnectionEntry, *, service: str | None = None
    ) -> ConnectionEntry:
        keychain = self._keychain
        if keychain is None or not self._writes_keychain(entry):
            return entry
        service = service or app_keychain_service(entry.name)
        keychain.set(service, "access_key_id", entry.access_key_id or "")
        keychain.set(service, "secret_access_key", entry.secret_access_key or "")
        if entry.session_token:
            keychain.set(service, "session_token", entry.session_token)
        else:
            keychain.delete(service, "session_token")
        return replace(
            entry,
            credentials=f"keychain:{service}",
            access_key_id=None,
            secret_access_key=None,
            session_token=None,
        )

    def _read_keychain_service(
        self, service: str
    ) -> tuple[str | None, str | None, str | None] | None:
        if self._keychain is None:
            return None
        return (
            self._keychain.get(service, "access_key_id"),
            self._keychain.get(service, "secret_access_key"),
            self._keychain.get(service, "session_token"),
        )

    def _read_keychain_credentials(
        self, entry: ConnectionEntry | None
    ) -> tuple[str | None, str | None, str | None] | None:
        if (
            self._keychain is None
            or entry is None
            or not (entry.credentials or "").startswith("keychain:")
        ):
            return None
        service = (entry.credentials or "").removeprefix("keychain:")
        return (
            self._keychain.get(service, "access_key_id"),
            self._keychain.get(service, "secret_access_key"),
            self._keychain.get(service, "session_token"),
        )

    def _restore_keychain_service(
        self, service: str | None, secrets: tuple[str | None, str | None, str | None] | None
    ) -> list[Exception]:
        errors: list[Exception] = []
        if self._keychain is None or service is None:
            return errors
        if secrets is None:
            return errors
        for key, value in zip(
            ("access_key_id", "secret_access_key", "session_token"),
            secrets,
            strict=True,
        ):
            try:
                if value is None:
                    self._keychain.delete(service, key)
                else:
                    self._keychain.set(service, key, value)
            except Exception as exc:
                errors.append(exc)
        return errors

    def _discard_keychain_service(self, service: str) -> list[Exception]:
        errors: list[Exception] = []
        if self._keychain is None:
            return errors
        for key in ("access_key_id", "secret_access_key", "session_token"):
            try:
                self._keychain.delete(service, key)
            except Exception as exc:
                errors.append(exc)
        return errors

    @staticmethod
    def _next_revision_service(name: str, old_entry: ConnectionEntry | None) -> str:
        active = S3ConnectionsVM._service_from_entry(old_entry)
        slot = 1 if active == app_keychain_revision_service(name, 0) else 0
        return app_keychain_revision_service(name, slot)

    @staticmethod
    def _service_from_entry(entry: ConnectionEntry | None) -> str | None:
        if entry is None or not (entry.credentials or "").startswith("keychain:"):
            return None
        return (entry.credentials or "").removeprefix("keychain:")

    def _delete_keychain_credentials(self, entry: ConnectionEntry | None) -> None:
        if self._keychain is None or entry is None:
            return
        spec = entry.credentials or ""
        if not spec.startswith("keychain:"):
            return
        service = spec.removeprefix("keychain:")
        if self._service_is_still_referenced(service):
            return
        for key in ("access_key_id", "secret_access_key", "session_token"):
            self._keychain.delete(service, key)

    def _service_is_still_referenced(self, service: str) -> bool:
        credential_ref = f"keychain:{service}"
        return any(
            entry.credentials == credential_ref
            for entry in self._config_store.load().connections.values()
        )

    def _ensure_credential_service_available(self, entry: ConnectionEntry, service: str) -> None:
        if self._writes_keychain(entry) and self._service_is_still_referenced(service):
            raise ConfigError(
                "another connection uses this keychain entry; "
                "give this connection its own entry for credentials"
            )

    def _ensure_writable(self) -> None:
        if self._config_store.read_only:
            raise ConfigError("configuration is read-only; connection changes are unavailable")


def _normalized_secret(value: str | None) -> str | None:
    return (value or "").strip() or None


def _rollback_failure(
    operation: str,
    original: BaseException,
    rollback_errors: list[Exception],
) -> RuntimeError:
    details = "; ".join(f"{type(error).__name__}: {error}" for error in rollback_errors)
    return RuntimeError(f"{operation} failed ({original}); rollback incomplete: {details}")


__all__ = ["S3ConnectionsVM", "entry_from_s3_form"]
