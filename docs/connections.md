# Connections

Use connections to select an AWS profile or an S3-compatible endpoint.
See the [cookbook](cookbook.md) for a local S3Mock setup example.

Before you start, have either an AWS profile (create one with `aws configure`
or `aws configure sso`) or an S3-compatible endpoint URL with its access keys.
For a first setup in the app, see [First-run flow](#7-first-run-flow).

A **Connection** is the unit aws-tui authenticates as. Two kinds:

- `kind = "aws"` — uses the standard boto3 credential chain (env,
  shared credentials, SSO cache, EC2 IMDS, ECS task role). Auto-
  discovered from `~/.aws/{config,credentials}` on every launch.
- `kind = "s3-compatible"` — for MinIO, Cloudflare R2, Backblaze B2,
  Wasabi, Ceph, SeaweedFS, anything with an S3-compatible API.

![aws-tui deployment boundaries showing the local process, platform config and keychain, multiple profile-scoped AWS accounts and regions, and optional S3-compatible endpoints.](diagrams/img/deployment.png)

Each connection has its own session and endpoint routing. Hand-edited entries
can share a keychain credential reference. Settings protects those shared
references when credentials change.

## 1. Config Schema
```toml
[connections.kaveh-dev]
kind = "aws"
profile = "kaveh-dev"
region = "us-east-1"

[connections.minio-local]
kind = "s3-compatible"
endpoint_url = "http://localhost:9000"
region = "us-east-1"
credentials = "keychain:minio-local"      # or env:PREFIX_, aws-profile:name, static
force_path_style = true
verify_tls = true                         # default; no effect on an http:// endpoint

[connections.r2-personal]
kind = "s3-compatible"
endpoint_url = "https://<account>.r2.cloudflarestorage.com"
region = "auto"
credentials = "keychain:r2-personal"
force_path_style = false

[defaults]
connection = "kaveh-dev"
theme = "carbon"
```

Connection fields such as `profile`, `region`, `endpoint_url`,
`credentials`, `access_key_id`, `secret_access_key`, and `session_token`
must be TOML strings when present. `protected`, `force_path_style` and `verify_tls`
must be TOML booleans (`true` / `false`), not quoted strings. `endpoint_url` must be an HTTP(S) endpoint. URL paths are preserved, but
do not include URL username/password, query strings, or fragments.

The config loader checks the value types, `kind`, `endpoint_url` and the
credential specification, so an entry that fails these checks stops with a
configuration error before a client is created. The Settings form is stricter:
the name must be 1 to 32 letters, digits, `-` or `_`, the region is required,
and botocore must accept the endpoint host and the region. A hand-edited entry
outside the form rules still loads, but its S3 calls fail when botocore refuses
its host or region. A key or table that
aws-tui does not know is also an error, so a misspelled `protected` cannot leave a
connection unprotected. The setup screen and **Settings → S3-Compatible Connections**
name the key. Use a `#` comment for your own notes.

Every S3-compatible entry requires one of the credential specifications below;
`static` also requires nonblank `access_key_id` and `secret_access_key`.

Keys by kind: `profile`, `region` and `protected` apply to both kinds.
`endpoint_url`, `credentials`, `access_key_id`, `secret_access_key`,
`session_token`, `force_path_style` and `verify_tls` apply only to
`kind = "s3-compatible"`. An `aws` entry that sets one of them still loads, and
aws-tui ignores the key. It logs a warning that names the ignored keys and never
their values. Today aws-tui only warns. A future release will refuse those keys on an `aws`
entry as configuration errors, so move them to an `s3-compatible` entry now.

## 2. Credential sources for S3-compatible connections
The `credentials` field is dispatched at runtime:

| Spec | Source |
|---|---|
| `keychain:<service>` | OS keychain via the Python `keyring` library; backend depends on platform. Accounts: `access_key_id`, `secret_access_key`, and optional `session_token` |
| `env:PREFIX_` | `${PREFIX}_ACCESS_KEY_ID` + `${PREFIX}_SECRET_ACCESS_KEY` + optional `${PREFIX}_SESSION_TOKEN`; the trailing underscore is part of the configured prefix |
| `aws-profile:<name>` | An existing entry in `~/.aws/credentials`, including optional `aws_session_token` for temporary credentials |
| `static` | Inline `access_key_id` / `secret_access_key` / optional `session_token` in `config.toml` — startup warning toast |

Recommended order of preference: `keychain` ▸ `env` ▸ `aws-profile`
▸ `static`. The in-TUI Settings form writes credentials to the OS keychain
and persists only a `keychain:` reference in `config.toml`. Initial saves use
`keychain:aws-tui:connections/<url-escaped-name>`. The `<url-escaped-name>`
uses URL escaping for the connection name, so names containing `/`, `:`, or
spaces cannot collide.

Atomic credential updates alternate between
`keychain:aws-tui:connection-revisions/<url-escaped-name>/0` and
`keychain:aws-tui:connection-revisions/<url-escaped-name>/1`, switch the
config to the newly written revision, and then remove the superseded service. The two-slot scheme keeps rollback-safe committed generations without
accumulating keychain entries. Hand-authored legacy `keychain:<service>` references and `static` entries remain
readable; editing a static entry through Settings migrates it to keychain-backed
storage. Editing an `env:` or `aws-profile:` entry keeps that reference unless
you change its keys; changed keys are saved to the keychain.

Connection setup uses the same validated form and persistence owner as
Settings; **Save and open** also explicitly selects the saved connection.

## 3. Auto-Discovery and SSO Cache Probe
aws-tui reads its connection sources again each time it lists connections,
for example at launch, at **Retry discovery** and at each `Shift+S` press.
The sources are:

1. `[connections.*]` entries in `<config-dir>/config.toml`
2. AWS profiles in `~/.aws/config` and `~/.aws/credentials` —
   auto-promoted to `kind = "aws"` with `profile = "<name>"`. Their source is
   `auto-aws-profile`.

Explicit entries win on name collision. The source picker does not mark
auto-discovered entries. Their connection name is the profile name, so the
picker shows them as `name · region`. The first-run screen shows the source of
each connection under its name: `config` or `auto-aws-profile`.

Set `AWS_CONFIG_FILE` or `AWS_SHARED_CREDENTIALS_FILE` to override the two
shared AWS files; aws-tui expands `~` and environment variables in either
path.

At startup without `--profile` or `--connection`, aws-tui first reads
`config.toml` and the two shared AWS files. If one of them cannot be read or
parsed, aws-tui opens **Connection setup** ([§7](#7-first-run-flow)) and
selects no connection. Fix the file, then choose **Retry discovery**.
Otherwise aws-tui selects the first match in this order:

1. `[defaults].connection`, if it names a known connection.
2. The connection for the profile in `AWS_DEFAULT_PROFILE`, or in
   `AWS_PROFILE` when `AWS_DEFAULT_PROFILE` is unset or empty. As in botocore,
   `AWS_DEFAULT_PROFILE` comes first. An explicit `kind = "aws"` entry for that
   profile wins over the auto-discovered profile. If the variable names no
   known profile, aws-tui does not try the other variable and goes to step 3.
3. The first connection in resolver order. That order is every explicit
   `[connections.*]` entry — s3-compatible entries included — followed by
   auto-discovered AWS profiles, so an explicit connection wins the fallback
   over any profile.

If the selected connection is S3-compatible and its credentials cannot be
read, for example from a locked keychain, aws-tui also opens **Connection
setup**. It does not try another connection.

Otherwise, aws-tui tries to open the selected connection in S3. If it fails,
aws-tui marks it unreachable for the session. Causes include an expired SSO
token or an endpoint that does not respond. A toast reports the failure, for
example `Source: dev SSO session expired — trying next`.

Next, aws-tui tries each other connection in resolver order and opens the first
one that works. The active connection can therefore be a different account
than the selected one. Both panes show local storage only when every connection
fails or the launch budget runs out ([§4](#4-switching-between-connections-at-runtime)).

When another connection opens, the selected one stays marked unreachable.
`Shift+S` skips it, and the command palette does not offer it as an S3 source.
To open it in S3 again, relaunch aws-tui, or start it with `--connection NAME`
or `--profile NAME`.

If access differs from your shell, compare the selected connection, profile
and region. A known `[defaults].connection` wins over both environment profile
variables; changing those variables alone cannot override it.

Use `aws-tui --profile NAME` to select an existing AWS profile explicitly.
Use `aws-tui --connection NAME` to select an exact configured connection.
These flags are mutually exclusive and override ordinary default selection.
See [launch selectors](cookbook.md#18-open-a-source-service-or-directory-from-the-cli)
for session overrides and failure behavior.

For AWS connections, region resolution follows the explicit connection
region, the selected profile's configured region, `AWS_DEFAULT_REGION`, then
`us-east-1`. The profile's region can come from `~/.aws/config` or
`~/.aws/credentials`; as in botocore, a `region` in the credentials file wins
over the one in the config file. The AWS CLI and botocore use `AWS_DEFAULT_REGION` before the
profile's region, so a shell with that variable set can use a different region
than aws-tui.

Auto-discovered profiles do not need an application configuration entry.
Saving their protection setting in Settings creates one. For other persistent
overrides, add a `[connections.<name>]` block using the schema in [section 1](#1-config-schema).

For each SSO-backed AWS connection, aws-tui checks the cached SSO token
**without calling AWS**:

- It finds the SSO cache file the same way as the pinned botocore version.
- It reads `expiresAt` and compares it with the current UTC time, with a
  60-second margin.
- An expired access token still counts as `connected` when the cache also holds
  a refresh token and a client registration that has not expired. botocore
  refreshes the token on the next AWS call.
- The result is `connected`, `expired` or `missing`.

SSO-backed profiles use local AWS config and SSO cache reads only; no AWS
network call. For non-SSO AWS profiles with no `sso_session` /
`sso_start_url`, the offline probe returns `connected`; live boto calls then
validate shared credentials, `credential_process`, env, or role-backed
credentials.

### 3.1. Recovering credentials without relaunching

Repair credentials outside the application, then choose **Retry active source
credentials** from the command palette (`:`). In S3 credential/error contexts
and Glue/Athena, `a` also retries; EMR uses it for the application picker. For an expired
SSO session, run `aws sso login --profile <name>`. For missing non-SSO
credentials, repair the shared credentials, `credential_process`, environment,
or role source and verify it with `aws sts get-caller-identity --profile
<name>`. aws-tui never runs the AWS CLI or writes credentials.

The retry acts on the active connection only. After a startup fallback
([§3](#3-auto-discovery-and-sso-cache-probe)), the active connection is the
selected one that failed, not the last candidate that startup tried. The
banner and the Glue, Athena and EMR pages name that same connection, so the
retry, the banner and those pages agree.

Startup can end with both panes local, because every connection failed or the
launch budget ran out during or between attempts. The active connection is then
the selected connection, and a retry tries it again.

Startup does not switch to a connection whose SSO session has expired or that
has no AWS credentials. It also does not switch to a connection whose offline
check fails or whose secrets cannot be read. If startup switched to none of the
connections it tried, the active connection is the selected one. When both
panes are local, select S3 in the navigation
([§4](#4-switching-between-connections-at-runtime)) or relaunch to retry the
selected connection.

The retry is pinned to the active connection's name, kind, region, profile,
endpoint, and routing options. Credential values may rotate, but a profile or
endpoint change is rejected so the retry cannot silently switch accounts or
servers. It refreshes only the active read surface and never repeats a query,
job submission, transfer, or other mutation.

The existing service, content,
path, and selection remain in place when recovery fails or becomes stale. Fixed guidance distinguishes expired SSO, missing credentials, access denied,
and network failures without exposing provider error text or credential
material.

Settings refuses a credential update if its target keychain service is referenced
by another connection. Give the connection an unshared credential reference before
saving new credentials. This also applies when recreating a deleted connection
whose keychain service remains shared.

## 4. Switching between connections at runtime

Every connection the resolver returns — AWS profiles, manually-configured
`s3-compatible` entries, and auto-discovered AWS profiles alike — joins
a single in-app source-cycle on the focused pane. The ring starts with `local`, followed by explicit `[connections.*]` entries in config-file order and regardless of kind. Auto-discovered AWS profiles from `~/.aws/config` and `~/.aws/credentials` follow.

An explicit entry whose name
matches a discovered profile shadows it, so each name appears once. Press
**`Shift+S`** (or `S`) on a pane to step through it:

```
local
  → s3-compatible · minio-local · localhost:9000     [connections.minio-local]
  → aws s3 · prod · us-east-1                        [connections.prod]
  → s3-compatible · r2-prod · <account>.r2.cloudflarestorage.com
  → ... (every other explicit [connections.*] entry, in file order)
  → aws s3 · dev-sso · us-west-2                     discovered [profile dev-sso]
  → aws s3 · analytics · eu-west-1                   discovered [profile analytics]
  → ... (every other discovered profile not shadowed by an explicit entry)
  → local   ← wraps
```

Why this is useful day-to-day:

- **Multi-account AWS work** — if you have several `[profile *]` blocks
  in `~/.aws/config` (typical for orgs with multiple AWS accounts or
  SSO permission sets), `Shift+S` is the fastest way to jump between
  them. One keystroke per profile; the pane re-mounts in place with
  the new identity in the bottom border subtitle. No command palette,
  no modal, no re-launch.
- **Multiple `s3-compatible` endpoints** — there's no fixed limit. Add
  MinIO, Cloudflare R2, Backblaze B2, Wasabi, Ceph or SeaweedFS endpoints
  in the in-app Settings nav page, or by hand as `[connections.<name>]`
  blocks. A new entry joins the cycle at the next `Shift+S` press: each
  press reads `config.toml` again. If the file is not valid, `Shift+S`
  keeps the current source and a toast says so.
- **Bounded launch fallback** — automatic startup attempts share one 90-second
  budget across the ordered connection list. Connections that do not fit in
  that launch budget remain available for explicit selection after the local
  fallback mounts.
- **Cross-account / cross-vendor transfers** — select one account in each pane.
  Each pane cycles independently. Press `c` to copy or `m` to review a move
  between them, without an intermediate local file.
  See [file operations](services/s3.md#5-file-operations)
  for confirmation, conflicts and provider limits.

The `,` key opens **Settings** where you can add, edit, or delete
`s3-compatible` connections (see the
[`docs/cookbook.md` S3Mock walkthrough](cookbook.md#1-connect-to-and-switch-between-data-sources)).
AWS profiles are read-only from aws-tui's perspective — manage those
through the standard `~/.aws/` tooling.

The Settings connection list does not read keychain secrets. **Edit** loads
credentials only for the selected connection, while the interface remains responsive.
If the keychain requests access, complete its prompt. If loading fails, check
the connection configuration or unlock the keychain, then choose **Edit** again.

Your current form input remains available. New input, another selection, or
navigation prevents an older credential read from replacing the current form.

`Shift+S` filters out connections that have been observed unreachable
during the session in S3 panes (e.g. a stopped MinIO container). The startup
fallback also marks each connection that it could not open
([§3](#3-auto-discovery-and-sso-cache-probe)). A
one-line info toast names what was skipped on the first press. Selecting S3 from the nav after a local-only fallback retries the initial connection and clears that connection's unreachable mark. Pressing `r` on an unreachable pane and recovering it also clears the mark.

`Shift+S` reads the keychain only for the source that it is about to open. If
that source's credentials cannot be read, `Shift+S` skips to the next source
and a toast names the skipped one. For example, the keychain can be locked.
Startup and its fallback chain also read only the credentials of the source
that they try. An unreadable keychain entry of one connection therefore does
not stop aws-tui from opening another connection.

### 4.1. Source scopes and service identity

aws-tui has two source scopes. S3 keeps an independent source in each file pane. The left and right panes can intentionally point at different connections or local storage. Each pane selects its own source. EMR, Glue,
and Athena use a bordered picker to select an exact source, while `Shift+S`
cycles the single-context service through resolver order.

Single-context AWS
services use the app's one active AWS connection; selecting a
source rebuilds that service under the chosen profile and region. Single-context AWS services, including EMR Serverless and Glue,
intentionally do not consult or mutate the S3 pane reachability set. Athena
follows the same rule.

Authentication and service API failures remain visible in the mounted service
instead of filtering or removing the connection from that source ring. Only
connection-level S3 pane failures mark a connection unreachable.

The bordered EMR, Glue, and Athena picker displays an exact selectable source
as `connection-name · profile · region`, omitting `profile` when it matches
the connection name. EMR application selection plus Glue and Athena view/resource selections are scoped to service, connection name, and region. Switching back may restore a still-valid identifier without crossing account or regional boundaries. Use **`Shift+A`** to cycle EMR applications;
**`Shift+S`** always switches the service source.

Source cycling follows the resolver order of
[section 4](#4-switching-between-connections-at-runtime) without alphabetical
resorting. A Glue table's S3,
Athena, or Iceberg handoff is stricter. The handoff carries the catalog,
database, table, connection name and region. The app opens that exact
connection name and requires its region to match.

If that named connection is gone or its region changed, aws-tui shows an advisory and stays on the current service. It never picks the next profile as a substitute.

Athena is AWS-only: it never participates in an S3-compatible source ring. Its workgroup, catalog, database, history row, and saved-query selections are
scoped to the active connection name and region. Switching source cancels local loaders and result fetches and requests cancellation for any app-owned active Athena query. It awaits page shutdown before disposing the old Athena page and mounting a fresh page.

No old-profile rows are retained while
the new source loads.

Glue's Iceberg metadata requests use an Athena workgroup from the same
connection name and region. A remembered workgroup is revalidated against the
enabled workgroups visible to that profile; otherwise the first enabled
workgroup in Athena's returned order is selected. Workgroup, catalog,
database, table, snapshot, metadata rows, query history, results, and S3
artifacts never cross a connection/region scope. In [demo mode](configuration.md), `demo-dev`, `demo-prod` and
`demo-shared` each have their own Iceberg datasets.

## 5. Provider Configuration Patterns
aws-tui enforces only the connection fields it passes to botocore: an HTTP(S)
endpoint, region, addressing style, TLS verification choice, and credential
source. Use the storage provider's current documentation to choose the exact endpoint and region. Also determine whether path-style addressing is required. Set `verify_tls = false` only for a controlled development endpoint whose certificate cannot be verified. aws-tui shows a warning when that setting is active.

By default, botocore adds a CRC32 checksum to each upload. On an HTTPS
endpoint, it sends the checksum as an `aws-chunked` trailer. Some S3-compatible
services reject these trailers, so uploads to them fail. For such a service,
set `AWS_REQUEST_CHECKSUM_CALCULATION=WHEN_REQUIRED` in the environment. Or
set `request_checksum_calculation = when_required` in `~/.aws/config`, in the
`[default]` profile or in the profile that `AWS_PROFILE` names. Then botocore
sends a checksum only when the S3 API requires one. Batch deletes
(`delete_objects`) still send a CRC32 checksum, because the S3 API requires it
for them.

## 6. Recommended 1-Day MPU Abort Lifecycle Rule
Set a 1-day lifecycle rule to abort incomplete multipart uploads on
every bucket you write to from aws-tui (or any other tool). aws-tui uses
explicit multipart upload for non-empty S3 writes and aborts it on cancellation
or failure. A process termination or network failure can interrupt cleanup
before the abort reaches S3. Multipart upload IDs are not persisted for startup
recovery. The lifecycle rule provides the server-side backstop.

`put-bucket-lifecycle-configuration` replaces the bucket's entire lifecycle configuration with the document you send. Never apply a single-rule file to a bucket that already has rules. Fetch the
current rules and add this one. Review the merged result. Then put the merged document.

This is bucket-side advice, outside aws-tui; aws-tui makes no lifecycle calls.
You need the AWS CLI, `jq`, and IAM permission to read and write the bucket's
lifecycle configuration.

```bash
# 1. Fetch the current rules. Only a bucket with no lifecycle configuration
#    (NoSuchLifecycleConfiguration) may start from an empty rule list; any
#    other failure aborts so an auth or network error cannot masquerade as
#    "no rules" and wipe the bucket's policies in step 4. Run these steps as
#    a script. `exit 1` stops execution on other failures.
if ! aws s3api get-bucket-lifecycle-configuration --bucket <name> \
        > current-lifecycle.json 2> get-lifecycle.err; then
    grep -q NoSuchLifecycleConfiguration get-lifecycle.err \
        || { cat get-lifecycle.err; exit 1; }
    echo '{"Rules": []}' > current-lifecycle.json
fi

# 2. Append the abort rule to the existing Rules array. jq keeps every
#    other rule intact and replaces a previous abort-incomplete-mpu rule, so
#    the step is safe to rerun. The merged document holds only Rules: the
#    put rejects the other key that the get output can carry,
#    TransitionDefaultMinimumObjectSize.
jq '{Rules: (.Rules | map(select(.ID != "abort-incomplete-mpu")) + [{
      "ID": "abort-incomplete-mpu",
      "Status": "Enabled",
      "Filter": {},
      "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 1 }
    }])}' current-lifecycle.json > merged-lifecycle.json || exit 1

# 3. Keep the bucket's TransitionDefaultMinimumObjectSize. The put sets it
#    with its own option. Without the option, the put resets it to the
#    default.
size_args=()
min_size=$(jq -r '.TransitionDefaultMinimumObjectSize // empty' \
    current-lifecycle.json) || exit 1
if [ -n "$min_size" ]; then
    size_args=(--transition-default-minimum-object-size "$min_size")
fi

# 4. Review merged-lifecycle.json, then apply the merged document.
aws s3api put-bucket-lifecycle-configuration \
    --bucket <name> --lifecycle-configuration file://merged-lifecycle.json \
    "${size_args[@]}"
```

For a bucket with no existing rules the merged document is exactly:

```json
{
  "Rules": [
    {
      "ID": "abort-incomplete-mpu",
      "Status": "Enabled",
      "Filter": {},
      "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 1 }
    }
  ]
}
```

## 7. First-run flow
When no connection resolves, the main screen shows **Connection setup** with
three separately focusable actions:

1. **Add S3-compatible connection** opens the existing Settings form. Validation
   keeps **Save and open** disabled until the required fields are valid. Saving
   stores credentials in the OS keychain, persists a `keychain:` reference in the
   application config, and opens S3 without restarting.
2. **AWS profile setup** displays instructions for `aws configure` or
   `aws configure sso`. Run those commands and any required `aws sso login`
   outside aws-tui, then return to the app.
3. **Retry discovery** refreshes local connection metadata and the navigation
   rail. It does not probe credentials or start provider requests. Select a
   listed connection to probe and open it.

The rail displays the literal origin of each row: `config`, `auto-aws-profile`,
or `demo`. **Connection setup** in the rail returns from Settings to setup. Invalid configuration, no connections, and failed credential probes display
separate recovery instructions. Fix configuration outside the app and retry;
refresh failed credentials outside the app and select the row again.

If discovery cannot read credentials from the keychain, setup remains usable
and shows guidance to check keychain access and application configuration,
then **Retry discovery**. Retry after repairing access does not open a source.

AWS config and credentials files are read-only throughout this flow. Cancel
closes an unsubmitted form and preserves the exact application-config bytes or
its absence. While a save is pending, editing, Save, and Cancel are disabled. Navigating away does not undo a committed save; its completion does not
supersede the newly selected screen.

While the app remains open, a save that
finishes after navigation reports success or failure in a notice without
moving focus. After a successful save, reopen Settings to refresh its rows,
or choose **Connection setup** to select the saved connection.

The setup actions, form, and rail choices are reachable by keyboard at 120×40. Tab and Shift+Tab move focus, Enter activates the focused control, and Esc cancels an unsubmitted form.

## 8. Transfer history and interrupted journals
aws-tui writes a durable JSONL `begin` record under
`<cache-dir>/transfers/<id>.jsonl` while each transfer is active. A copy, move,
delete or History retry with verified connections saves a durable history
summary before it removes its active journal. Startup scans the current-schema
interrupted journals of these operations in a background worker and shows their
outcomes as unknown in Recovery. Historical-version transfers, folder uploads
and syncs keep only the diagnostic journal. They save no summary and do not
appear in History or Recovery; see
[What gets saved](cookbook.md#41-what-gets-saved).
Legacy diagnostic streams are excluded from History and Recovery. Automatic replay and multipart resume,
including persisted upload IDs, remain unsupported; see the
[cookbook](cookbook.md#4-inspect-transfer-history-and-recovery-after-a-restart) for
inspection and cleanup.
The same scan puts back the original of a local overwrite that stopped
halfway; see [An overwrite that stopped halfway](cookbook.md#44-an-overwrite-that-stopped-halfway).

Recovery does not replace a service while an Athena query or EMR cancellation is active.
Edits and selection changes made during its verification read invalidate the candidate.
Retry after the operation finishes or the selected read target settles.


## 9. Connection protection

Open **Settings → Connection protection**. Each row identifies its connection,
kind, region and current policy. Select **Enable protection** to block new remote
changes through that connection. Existing configurations default to unprotected.
Saving a discovered AWS profile creates a persistent connection entry.
Credential edits preserve the policy. Demo mode disables these controls.

You can also set the boolean directly:

```toml
[connections.analytics]
kind = "aws"
profile = "analytics"
protected = true
```

Protected file panes and AWS service source selectors display **Protected**.
Each pane keeps its own connection policy. A local pane remains writable when
its remote companion is protected.

| Operation through a protected connection | Policy |
| --- | --- |
| Browse metadata, list objects, inspect details or read existing results | Allowed |
| Download objects or historical versions to an unprotected destination | Allowed |
| Upload, sync, delete, move, rename or create an S3 folder marker | Blocked |
| Recover an historical object version to a new S3 key | Blocked |
| Retry a transfer that writes to the protected destination | Blocked |
| Move from a protected source, including a download that deletes its source | Blocked |
| Submit an EMR run or start an Athena query | Blocked |
| Inspect Iceberg metadata through a new Athena execution | Blocked |
| Cancel an existing Athena query or EMR run | Allowed under existing ownership and confirmation checks |

The table covers the shipped services. Contributors: a new service must bind
its client to the protection guard to block remote changes on a protected
connection. See [Adding a New Service](adding-a-service.md#2-steps), step 2.

The application checks the bound connection after confirmation and before a
provider mutation starts. Changing the visible source does not redirect an
approved operation. Accepted provider calls retain their cleanup behavior;
later calls in a batch receive fresh checks. A refusal can leave earlier,
successful batch items in place. Review the transfer outcome before retrying.
Disabling protection never replays blocked work.

This setting is an application guard, not an AWS authorization boundary.
[AWS Identity and Access Management](https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies.html) remains authoritative. Other clients and
separately configured aliases can still use their own permissions. Names such
as `prod` do not enable protection automatically. Use the protected configured
connection explicitly when launching with `--connection`.
