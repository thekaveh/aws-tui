# Configuration Reference

This reference covers file locations, environment variables, localization,
transfer history, keybindings, saved navigation and local SQL drafts.

## 1. File locations

`<config-dir>` and `<cache-dir>` are platform-specific; see
[Supported Platforms](platforms.md#1-quick-reference) for exact
macOS, Linux, and Windows paths. Existing legacy XDG directories are
preserved when present.

| Path | Contents |
|---|---|
| `<config-dir>/config.toml` | Connections, defaults, keybindings and the `[athena]` drafts setting |
| `<config-dir>/workspaces.json` | Named navigation workspaces and bookmarks |
| `<config-dir>/athena-drafts/<id>.json` | Opt-in local Athena SQL drafts |
| `<config-dir>/sql-snippets.json` | Athena SQL snippet library, stored as plain text |
| `<config-dir>/theme.tcss` | Optional `.tcss` overlay over the active theme |
| `<config-dir>/themes/<name>.tcss` | Optional full custom themes |
| `<cache-dir>/log/aws-tui.log` | JSON-lines log (rotated 5 MiB × 5) |
| `<cache-dir>/transfers/<id>.jsonl` | Per-transfer interrupted-operation diagnostics |
| `<cache-dir>/transfers/history/` | Transfer history records |
| `<cache-dir>/crash/<ts>.txt` | Full traceback + log/action tail per crash |

`config.toml` accepts only the tables `[connections.<name>]`, `[defaults]`,
`[keybindings]` and `[athena]`, and only the keys that these guides describe. A file
with any other table or key is refused as a whole. No configured connection opens
until you repair it. Which connection keys apply to each `kind` is listed in
[Connections](connections.md#1-config-schema).

A `[keybindings]` value that is not a string or a list of strings, for example
`false` or `1`, is a configuration error: aws-tui refuses the whole file, as for
an unknown key.

An unknown action in `[keybindings]` does not refuse the file. Instead, aws-tui
writes a warning to its log and ignores the whole `[keybindings]` table, so
every action keeps its default key. A key collision between two actions, or a
malformed key, has the same effect. See [Keybindings](keybindings.md#2-customizing).

A change made in the app edits only the affected lines of `config.toml`. Your
comments, order and spacing stay. Removing a connection also removes the comments
inside it and directly above it. A comment at the top of the file stays, and so does
a comment with a blank line after it.

The app rewrites the whole file without comments if it
cannot edit the file this way, for example when connections are written as inline tables
(`prod = { kind = "aws" }`) or dotted keys (`prod.kind = "aws"`).

## 2. Environment variables

| Variable | Default | Effect |
|---|---|---|
| `AWS_DEFAULT_PROFILE` | unset | Preferred AWS profile at launch when `[defaults].connection` is unset. Takes precedence over `AWS_PROFILE`. |
| `AWS_PROFILE` | unset | AWS profile fallback after `[defaults].connection` and `AWS_DEFAULT_PROFILE`, before the first connection in resolver order (explicit `[connections.*]` entries precede auto-discovered profiles). |
| `AWS_DEFAULT_REGION` | unset | Region fallback after an explicit connection region and the selected AWS profile's configured region, before `us-east-1`. |
| `AWS_CONFIG_FILE` | `~/.aws/config` | Overrides the shared AWS config path used for profile discovery. `~` and environment variables in the value are expanded. |
| `AWS_SHARED_CREDENTIALS_FILE` | `~/.aws/credentials` | Overrides the shared AWS credentials path used for profile discovery. `~` and environment variables in the value are expanded. |
| `AWS_TUI_DEMO` | unset | Truthy values `1`, `true`, and `yes` launch demo mode with seeded in-memory data. Equivalent to `aws-tui --demo`. |
| `${PREFIX}_ACCESS_KEY_ID` / `${PREFIX}_SECRET_ACCESS_KEY` / optional `${PREFIX}_SESSION_TOKEN` | per-connection | Read by `ConnectionResolver` when a `[connections.<name>]` entry in `config.toml` sets `credentials = "env:PREFIX_"`. See [Connections](connections.md) for the full pattern. |
| `XDG_CONFIG_HOME` | per-OS default | Linux and macOS: used by `platformdirs` when no legacy `~/.config/aws-tui` directory already exists. On macOS, the installed platformdirs must also support it (the locked 4.16.0 does; 4.4.0 and earlier always use `~/Library`). Windows uses the platform-native location regardless. |
| `XDG_CACHE_HOME` | per-OS default | Linux and macOS: used by `platformdirs` when no legacy `~/.cache/aws-tui` directory already exists. On macOS, the installed platformdirs must also support it (the locked 4.16.0 does; 4.4.0 and earlier always use `~/Library`). Windows uses the platform-native location regardless. |
| `AWS_TUI_TRANSFER_LINGER` | `3.0` | Seconds a finished transfer's row stays visible in the transfers overlay before it fades. aws-tui reads it once at launch. `0` removes a finished row after the next refresh. An invalid, negative or non-finite value uses `3.0`. |
| `TEXTUAL_SMOOTH_SCROLL` | `0` — aws-tui sets it at launch unless you already have | Textual's switch for the in-band window-resize protocol (DEC private mode 2048). aws-tui defaults it off so the `SIGWINCH` resize fallback stays live. The cost is that scrollbar drags animate instead of tracking the pointer and mouse coordinates stay whole cells — both already true on Terminal.app and iTerm2. Set it to `1` for Textual's own default. See [Window resize](platforms.md#31-window-resize). |

aws-tui does not launch AWS CLI SSO setup or write credentials. Run `aws sso
login --profile <name>` in a terminal when prompted. Then choose **Retry active
source credentials** from the command palette (`:`) without relaunching.
The app does not read `$PAGER` or
`$EDITOR` in v0.9.x. The Quick Look full-file `$PAGER` shell-out is specified
but not yet wired.

## 3. Localization

aws-tui is English-only in v0.9.x. User-facing strings are intentionally
hardcoded until a localization pass introduces translation bundles and
locale-aware formatting.

## 4. Transfer history and keybindings

Transfer summaries and current-schema interrupted journals live under the
application cache directory. The cache directory and its parent directories
must not be symbolic links: aws-tui keeps transfer records only where another
program cannot redirect them. If one of them is a link, aws-tui does not start
and names the directory and the link. Replace the link with a real directory.

On Linux and macOS, `$XDG_CACHE_HOME` can also choose the cache directory, but
only when no `~/.cache/aws-tui` exists. On macOS, the installed platformdirs
must also support it: the locked 4.16.0 does, but 4.4.0 and earlier always use
`~/Library` ([Platforms](platforms.md#1-quick-reference)).

Retention defaults to the newest 100 summaries;
there is no configuration setting for transfer resume or automatic retry.
**Clear history** removes validated owned metadata only and preserves active
operations and source/destination files. See [Cookbook](cookbook.md#4-inspect-transfer-history-and-recovery-after-a-restart).

The global `app.transfer_history` action defaults to `Ctrl+T`. Remap it through
`[keybindings]` as with other actions, or set it to `[]` to disable its shortcut.
An existing custom binding using `Ctrl+T` must be moved or the history action
remapped to avoid a new collision. See [Keybindings](keybindings.md#6-transfer-history-binding-migration).

## 5. Local Athena SQL drafts

Local SQL drafts default to off. Enable **Athena SQL drafts** in Settings or
add this setting to `config.toml`:

```toml
[athena]
sql_drafts = true
```

A missing or false setting creates no draft directory and performs no draft
reads or writes. Demo mode disables local SQL drafts. Settings shows the actual
draft directory and whether persistence is enabled.

Drafts retain the latest SQL for each complete query context on this device.
Schema version `1` stores only SQL, UTC creation/update timestamps, a stable
identifier, and connection name, region, workgroup, catalog, and database.
Results, execution state, credentials, and navigation state are not retained.

SQL is stored as plaintext. The directory uses private `0700` permissions and
record files use `0600` where POSIX permissions are supported; these are not
encryption. Unsupported filesystems may not enforce those permissions.

Retention allows at most `50` owned record files and `8_388_608` bytes (8 MiB)
across them, with at most `262_144` SQL UTF-8 bytes and `278_528` bytes per
record. Edits use a fixed `0.500` second debounce. These limits are not
preferences.

In Athena's **Drafts** manager, **Delete** removes the selected local record and
**Clear all** removes owned records. Settings **Disable and delete drafts** asks
for confirmation, turns persistence off, and deletes owned records. If cleanup
fails, **Retry draft cleanup** retries deletion while the setting stays off. Deleting or clearing does not recreate a draft from untouched editor text;
edit again to save a new revision.

Draft contents are not collected by
`doctor` or support diagnostics. See [Athena](services/athena.md#6-local-sql-draft-recovery)
for recovery and [Cookbook](cookbook.md#66-save-and-recover-local-sql-drafts)
for the keyboard procedure and shutdown limits.

## 6. Workspaces and bookmarks

Choose **Workspaces and bookmarks** from the command palette to save or open
navigation. The `app.workspaces` action has no shortcut, and `[keybindings]`
cannot assign one: an entry for it counts as an unknown action.
See the [keyboard procedure](cookbook.md#10-save-and-open-workspaces-and-bookmarks).

A workspace records its active service, connection name and region, plus both
known file-pane locations with independent sources. It also records known
Athena workgroup/catalog/database, Glue database/table and EMR application
selections for each visited source. A bookmark names one destination within
a workspace.

The separate JSON library uses schema version `1`. It contains navigation
fields only. It excludes credentials, SQL, result rows, query/job identifiers
and operation state. It does not restore a session automatically.
Local SQL drafts remain a separate, opt-in feature.

Limits are 100 workspaces, 100 bookmarks per workspace, 32 service scopes per
workspace and 1 MiB for the library. Names contain at most 80 characters.
Duplicate names are compared without case distinctions within their workspace
or library. Rename and delete preserve unrelated records.

Writes use a private temporary file and atomic replacement under the configuration
lock. POSIX directory/file modes are `0700`/`0600` where supported; the file
is plaintext. Invalid or unsupported-version libraries are reported and preserved.
Demo mode permits reading existing records but disables library writes.

Open checks current connections, regions, service support and saved resources
before adoption. It performs metadata reads, but submits no query or job and
replays no transfer or mutation. Missing destinations remain errors; Open does
not substitute another resource. Finish active operations before opening saved
navigation. Failed preparation preserves the current screen.


## 7. Connection protection

Use **Settings → Connection protection** or set `protected = true` in the
connection's configuration block. The default is false. See
[Connection protection](connections.md#9-connection-protection) for permitted
reads, blocked changes, cancellation and application-only limits.
