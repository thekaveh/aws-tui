# Architecture

![aws-tui five-layer architecture: Textual S3, EMR Serverless, Glue and Iceberg, and Athena views; Glue and Athena VM trees plus S3 and EMR view models; service plugins; domain operations with shared TableRef and QueryContext models; connection, configuration, keychain, platform-path, and logging infrastructure; the AWS Glue, Athena, S3, and Lake Formation boundary; CloudWatch log reads and explicit follow; optional direct-S3 DuckDB Peek; and a separate demo-mode composition boundary.](diagrams/img/architecture.png)

aws-tui has five layers with enforced forbidden edges. Each arrow points from
a layer to the layers that it may import:

```
View (Textual)   →  ViewModel (VMx), Domain ops, Infrastructure
                    (not aws_session, connection_resolver or composition)
ViewModel (VMx)  →  Domain ops, Infrastructure
Domain ops       →  Infrastructure
Service plugins  →  ViewModel (VMx), Domain ops, Infrastructure
```

Service plugins build the view models for their pages, so `services/` imports
concrete VMs. A view model never imports a service: `RootVM` reaches services
only through the protocol in `vm/services_protocol.py`. `services/` cannot
import Textual widgets.

`scripts/check-layers.sh` parses imports with `ast`, resolves relative
imports, and checks the banned edges in the script. It scans six subfolders:
the five layers' `ui`, `vm`, `services`, `domain` and `infra`, plus `demo`. The top-level
modules, including the composition roots `app.py` and `composition.py`, are not
scanned.

## 1. Layers

- **View** — Textual widgets and `.tcss` themes
    (`src/aws_tui/ui/`). Never touches `boto3`, `aioboto3`, or
    `botocore`. Talks to VMs via property reads + relay-command
    ``execute(...)``; binds to each VM's own ``on_property_changed``
    observable for change notifications, and uses the ``MessageHub`` only for
    cross-service and shell-wide messages (§4). The S3 root is the code-backed `DualPane` from
    `src/aws_tui/ui/widgets/dual_pane.py`, mounted through
    `src/aws_tui/ui/widgets/service_view_factory.py`; there is no `S3Page` class.

    `ContextPicker` provides bordered keyboard-focusable context selection, and
    EMR's specialized `ApplicationPicker` preserves its Rich application-state
    rendering. Both compose the shared `OverlayOptionList`. The trigger keeps its compact footprint while the choices use Textual's screen overlay. Thus, opening or closing a picker does not resize adjacent regions.

    Overlay geometry and
    dismissal remain view state rather than entering VMx. `ServiceTabStrip`
    renders a persistent segmented frame while providing one predictable focus
    stop for service-local views.

- **ViewModel** — VMx-based viewmodels with reactive commands and
    property-changed messages (`src/aws_tui/vm/`). Never imports
    Textual; tests run headless. `ServiceSelectionStore` is a VM-layer type in
    `src/aws_tui/vm/service_source_vm.py`, shared by the single-context service
    VMs rather than owned by Infrastructure. Subtrees:

    - `vm/chrome/` — persistent shell state (hint legend, toasts,
        and overlays like command palette / confirm / quick look / crash).
        `HintLegendVM` owns service-scoped action
        membership, configured shortcut labels, complete effect/prerequisite
        tooltips, availability, and fitting priority. The `HintLegend` view performs terminal-width measurement and centers a fitted one-line command row. Lower-priority hints still yield to `[:] more` and `[q] quit` rather than wrapping, without changing shortcut bindings.

    - `vm/file_manager/` — `DualPaneVM`, two `PaneVM` children, entry VMs, and
        transfer state. `DualPaneVM` owns cross-provider copy/move orchestration;
        each `PaneVM` owns one provider-backed projection and cursor.

        `S3Service` supplies the two pane providers. `CrossFsCopy` owns staging,
        commit, rollback, conflict handling, progress and cancellation.

        At startup, `TransferHistoryVM` loads persisted summaries and interrupted transfer records.
        `Ctrl+T` opens History and Recovery for explicit, endpoint-bound new-copy retries.
        Automatic replay and multipart resume remain unsupported.

    - `vm/table_clipboard_vm.py` — `TableClipboardVM`, an app-lifetime VMx
        component that retains one typed, replaceable table reference.

    - `vm/emr_serverless/` — `EmrServerlessPageVM` plus its
        `ApplicationsVM` / `JobRunsVM` / `JobRunDetailVM` / `JobRunLogsVM` / `DashboardVM` children
        (the read-mostly EMR Serverless browser with logs streaming and reviewed
        new-job or clone submission).
        Its immutable `ServiceSourceContext` carries the active connection name, optional distinct AWS profile, and region to the service view. The shared `ServiceSourceHeader` renders that identity above the EMR application picker.

        `ServiceSelectionStore` scopes remembered service selections by
        `(service_id, connection_name, region)`.
        `JobRunCloneVM` backs the new-job and clone forms in
        `vm/emr_serverless/clone_vm.py`. Each modal gets a new VM, using
        the selected application for a new job or the selected run for a clone.

    - `vm/glue/` — `GluePageVM` with independent Catalog, Jobs, and
        Crawlers child VMs. `GlueCatalogVM` owns a `GlueIcebergVM` child that
        appears only for tables classified as Iceberg and loads Snapshots,
        History, Manifests, Files, Partitions, and References independently.
        The page shares `ServiceSourceContext` and
        connection/region-scoped selection memory with the other
        single-context AWS services.

        `GluePageVM` owns page-scoped table and snapshot
        handoff capability checks. `GlueCatalogVM` publishes immutable,
        service-neutral `OpenS3LocationRequest` and table `OpenAthenaTableRequest`
        messages from the selected table; `GlueIcebergVM` publishes snapshot
        `OpenAthenaTableRequest` messages from the visible snapshot. They never mount
        a Textual view or construct a destination service themselves.

    - `vm/athena/` — `AthenaPageVM` with Query, History, Results, and Saved
        child VMs. The view composes Source, Workgroup, Catalog, and Database as
        individually framed selectors in an unframed row, followed by the tabs and
        active view. Its context and remembered selections are scoped by connection
        name and region; changing workgroup, catalog, or database invalidates the
        query context.

        Query work stays in the VM layer, while `domain/athena.py`
        owns boto mapping and `domain/sql_policy.py` fails closed before dispatch.
        `AthenaPageVM.open_table(...)` sets exact catalog/database context and
        prefills a quoted, context-relative `LIMIT 5` starter without executing it.
        `open_table_in_glue()` publishes `OpenGlueTableRequest` only when the
        current SQL resolves to one visible table.

        `AthenaAuthoringVM` owns local document metadata, file operations, and snippets.
        `AthenaCompletionVM` owns bounded schema reads and context-scoped completion caches.
        The Query view owns cursor placement, selected suggestions, and native undo history.
        Query execution remains in `AthenaQueryVM`; authoring does not submit SQL.

        SQLGlot parses queries, while the domain client maps Athena API responses.
        Generation and execution-identity guards prevent retired asynchronous work
        from publishing into a replacement context.

    - `vm/settings/` — `SettingsVM` (built per-mount when the user
        selects the Settings nav peer) and `S3ConnectionsVM` (singleton
        on `AppContext`, drives the in-app Connections CRUD).

    - Top-level `vm/nav_menu_vm.py` — `NavMenuVM` (renamed from
        `ServicesMenuVM`; `RootVM.services_menu` is a legacy alias) keeps the active
        service selected while focus moves into its content. The same layer includes
        `vm/content_host_vm.py` and `vm/root_vm.py`.

- **Service plugins** — Each top-level service has one folder under
    `src/aws_tui/services/`. S3 manages files and transfers.

    EMR Serverless provides application listings, run details, state filters and logs.
    Press `Shift+N` to review a new Spark job for the selected application.
    Press `c` to clone and edit a run, or `x` to request confirmed cancellation.

    Glue provides read-only Catalog, Jobs and Crawlers views.
    Athena provides read-only queries, history, results and saved-query views.

    `GlueService` composes both `GlueClient` and an Athena-backed
    `IcebergInspector`; `AthenaService` composes the query page.
    Each service implements the `Service` protocol (declared in
    `vm/services_protocol.py`, re-exported from `services/__init__.py`).

- **Domain** — `FileSystemProvider` protocol with `LocalFS` and `S3FS`
    implementations + the cross-FS copy/move engine + the transfer
    journal (`src/aws_tui/domain/`). The Norton-Commander unifier; the
    pane VMs treat both sides as the same protocol. Domain adapters perform the runtime AWS and filesystem I/O. `LocalFS` and `TransferJournal` access host storage. `S3FS`, `EmrServerlessClient`, `GlueClient`, and `AthenaClient` issue service operations and map external responses/errors into domain values.

    `TableRef` and `QueryContext` carry immutable table and
    execution identity. User-driven Glue and EMR lists use VMx token paging
    through the app's bounded composition specialization. Athena uses an
    app-owned bounded snapshot pager because VMx does not expose public snapshot
    hydration, while retaining VMx commands for execution and enablement.

    Both
    stop at explicit cumulative collection ceilings, and the UI distinguishes a
    safety-limit stop from an ordinary continuation. `IcebergInspector` uses
    `AthenaQueryRunner` to read bounded Iceberg metadata tables; Athena history
    hydrates each bounded page with one batch request.

    `ReadOnlySqlPolicy`
    validates both user and generated SQL. Raw AWS responses remain below VMs.

    `NavigationTarget` and `Workspace` carry immutable navigation intent.
    `WorkspaceStore` persists a versioned allowlist in the domain layer and
    uses Infrastructure's configuration transaction lock. Execution state,
    credentials, SQL and results are outside its schema.

- **Infrastructure** — Infrastructure owns credentials, configuration,
    OS-backed stores and the `AwsSession` client contexts.
    `ConnectionResolver` provides the configured AWS identities. `AwsSession`
    builds the SDK client contexts for the Glue and Athena domain adapters.
    `S3Service` and `EmrServerlessService` build their own `aioboto3` sessions
    from the resolved connection. Resolver order drives `Shift+S`;
    the VM-layer `ServiceSelectionStore` scopes workgroup and resource
    selections by service, connection name, and region.

    `ConfigStore`, `ThemeStore`,
    `KeymapStore`, `LogSink`, `CrashDump`, and `KeychainBackend` persist
    application and platform state. `ConfigStore` and Settings share endpoint
    and credential-source validation for S3-compatible connections.
    Infrastructure prepares those boundaries; domain adapters perform the
    provider operations.

`demo/` is a composition-only provider substitution outside the production
layers. Demo mode selects in-memory service adapters at the composition root;
production modules do not import the demo package.

### 1.1. Destructive move identity

`CrossFsMove` checks storage identity before publication or
source deletion. `MoveNamespaceResolver` resolves a concrete resource without
I/O; `S3FS` includes the bucket and literal key components, preserving configured
prefixes and repeated separators. A virtual service root has no single resource
and is refused, including in mixed local/S3 moves.

Different endpoint URLs do not establish separate backends. By default, S3
namespaces are unknown: a move onto the same bucket/key, or into its own
directory descendant, is refused across endpoint aliases. Different-key moves
retain the existing revision and conflict checks. Copy behavior is unchanged.

Provider API callers can supply `S3FS(move_namespace="trusted-store-id", ...)`
after independently verifying the backend namespace. Only two distinct,
explicit IDs establish disjoint stores; one unknown ID remains ambiguous.
These IDs are caller assertions, never inferred from URLs, DNS, profiles or
credentials. They cannot override an already-known same canonical endpoint/path.
This is not a connection-config option, backend discovery, or authorization
mechanism. The file manager exposes reviewed moves through `m`;
see the [S3 guide](services/s3.md#5-file-operations)
for operation conditions and provider limits.

### 1.2. Theme loading

`ThemeStore` in `infra/theme_store.py` builds the CSS of the active theme:

1. Load the raw built-in `<name>.tcss` from package data via
   `importlib.resources`, then append `operational-panes.tcss` as the
   shared operational layer.
2. If `<config-dir>/themes/<name>.tcss` exists, use it instead of that
   composed built-in. The full replacement bypasses the built-in composition
   (the raw built-in theme, then the shared operational layer).
3. If `<config-dir>/theme.tcss` exists, append it last.
4. Return the combined string.

`AwsTuiApp` adds that string to a copy of the stylesheet with `add_source`,
under one stable `read_from` key, so a theme switch replaces the previous
source. It validates the copy with `parse()`, installs it, and calls
`refresh_css()`. A failed switch keeps the previous stylesheet. If the
configured theme fails at startup, `ThemeStore.load_builtin` applies the
default built-in theme without either user file.

The appended overlay wins ties by source order, but a more specific theme rule
still wins. The theme and the overlay are one source, so a token that the
overlay redefines does not change the theme rules before it. A theme-only token
such as `$bg` changes only the overlay rules after the definition. A Textual
palette name such as `$accent`, `$border`, `$surface` or `$foreground` is
different. Textual's parser copies its shared token table shallowly, so the
definition extends the shared token list, and the packaged `DEFAULT_CSS` of
widgets and dialogs that mount later takes the overlay value.
`_parse_with_widget_default_css` therefore parses a candidate with the default
CSS of every loaded widget class, and an invalid value refuses the candidate.
The user guide states these rules in [Theming](theming.md#31-overlay-rules).

## 2. Composition root
The two top-level files `src/aws_tui/composition.py` and
`src/aws_tui/app.py` are the only modules permitted to import from
every layer. `composition.py` builds the dependency graph; `app.py`
is the Textual `App` subclass that mounts widgets and wires action
handlers.

`composition.py` also constructs the app-lifetime `TableClipboardVM` and the
`infra` clipboard port.

`app.py` owns the single clipboard writer that every copy goes through, including the one that follows the typed request. It writes OSC 52 and asks the port. It then reports the port's result. The OS clipboard took it, a helper was there and failed, or there was no helper and only the terminal was written. The VM remains the authoritative in-app clipboard.

`ActionRegistry` is also rooted in `app.py`. `Shift+Q`, `Shift+V`, command-palette entries, and the Iceberg arrow button dispatch the same registered Glue actions. The Glue VMs then publish a single typed Athena request path.

`service_navigation.py` owns service-navigation generations, task-scoped selection
suppression, serialization locks, pending navigation/rollback tasks, and remembered
S3 fallback identity. Its `ServiceNavigation` collaborator applies transfer-drain,
required-connection, retry, adoption and failure policy through explicit typed operations.
It imports no Textual code and can be tested without constructing the application.

`AwsTuiApp` adapts UI events, worker operations, focus and widget publication.
It passes live model access and per-attempt view operations to the navigation owner.
Service-specific table/editor snapshots remain with their existing transaction logic;
their model-adoption calls use the same owner. `ContentHostVM` retains candidate
construction, setup, shutdown and disposal. Action routing and application shutdown
remain in the composition root.

`workspace_restore.py` prepares saved navigation through isolated service candidates
and normal resource selectors. The app checks source and saved-record ownership
before publication. Single file bookmarks stage one pane; companion reads belong
to the adopted file manager. `WorkspaceLibraryVM` owns disk operations beyond
the lifetime of its modal and drains them during application shutdown.

At startup, automatic connection attempts consume one shared 90-second budget;
untried sources remain available for explicit selection after the local fallback
mounts.

## 3. Lifecycle

![aws-tui content lifecycle showing widget-worker drain before VM disposal, transactional source rollback, and ordered application shutdown.](diagrams/img/lifecycle.png)

![aws-tui operation states: the query, transfer, EMR job run, and log-pane lifecycle enums, each shown from its initial state through its terminal states, with the transitions the app owns distinguished from the ones AWS owns.](diagrams/img/operation-states.png)

Those four enums are independent. A transfer cancelled mid-flight says nothing about the query that produced its source. The app requests EMR cancellation or cloning through service APIs. AWS owns job-run transitions; the app observes the reported state.

Disposal order is the part that cannot be read off the code. A widget's workers must drain before its view model is disposed. Otherwise, a late callback resumes against a disposed VM.

VMx components implement `construct → destruct → dispose`. Hosted service VMs
may additionally expose app-owned asynchronous `setup` and `shutdown` hooks;
those hooks are not a VMx lifecycle phase. The `RootVM` constructs the chrome and content-host children
depth-first; `ContentHostVM.set_content(new)` disposes the previous
content via the same cascade.

When outgoing content exposes `shutdown`, `ContentHostVM.set_content(...)` awaits it before calling `dispose`. Hosted VM shutdown is awaited before disposal. If adoption raises, the host disposes the unadopted candidate. If `set_content` returns `False`, the caller still owns the candidate and must await its `shutdown` and dispose it. Every hosted service's owned operations drain before
teardown. App shutdown is task-owned and idempotent.

Explicit quit and Textual unmount (including fatal teardown) await the same sequence. First, stop navigation intake and drain transfers, setup, queries, and preview workers. Then close every aioboto3 client and dispose subscriptions and the VM tree. Finally, flush and close logs so teardown diagnostics remain available (§6.4 of the original design spec, `docs/superpowers/specs/2026-06-13-aws-tui-design.md` in the repository).

Navigation closes intake synchronously before the app stops its workers.
After the service-lock barrier, its owner cancels and drains navigation tasks,
then drains rollback tasks without cancelling their durable cleanup.
Superseding external navigation cancels older handoffs without joining them under that lock.

## 4. Messaging

![aws-tui operational flows for local and S3 transfer, Glue-to-Athena query handoff, S3 result artifacts, bounded S3 or CloudWatch EMR log loading/follow, and optional direct-S3 DuckDB Peek.](diagrams/img/operations-flow.png)

The figures distinguish SDK clients from the optional local DuckDB engine.
The connection-owned `EmrServerlessLogsClient` facade serves S3 and CloudWatch reads.
`JobRunLogsVM` owns explicit CloudWatch follow polling; this is not AWS Live Tail.
Readers need `logs:DescribeLogStreams` and `logs:FilterLogEvents`; EMR job writer permissions are separate.
See [EMR log sources, bounds and credentials](services/emr-serverless.md#21-cloudwatch-source-and-loaded-data).

For Peek, `GlueIcebergVM` delegates to `IcebergPreviewVM` and the injected `DuckDbPort`.
Its optional `NativeDuckDb` implementation reads source S3 directly using the selected profile and region credential chain.
It requires source permissions and any applicable KMS decryption access.
Athena or Lake Formation query grants alone do not authorize these reads.

DuckDB extensions need `extensions.duckdb.org` unless compatible copies are cached.
The Peek scan does not execute Athena; loading metadata tabs can still execute Athena queries.
Row limits do not bound S3 bytes, requests or charges.
See [Peek prerequisites and costs](services/glue.md#32-preview-table-rows).

![aws-tui table handoff sequence from a Glue catalog selection through identity validation, Athena page adoption, prefill without execution, an explicit user run, and the result handoff to the S3 pane, with a rollback path back to the composition root.](diagrams/img/table-handoff.png)

The sequence above carries what the flow boxes cannot: the ordering and the await points. It also shows that a generated statement waits for an explicit run. A failure during handoff adoption restores the outgoing snapshot. A later
query failure stays in Athena and does not restore the outgoing Glue page.

Cross-service and shell-wide event communication goes through the session's
single `MessageHub`. Parent VMs orchestrate their owned children directly when
the interaction stays inside one subtree. Custom envelopes (defined in
`src/aws_tui/vm/messages.py`):

- `ConnectionChangedMessage`, `ConnectionProtectionChangedMessage`,
  `ThemeChangedMessage`, `TransferProgressMessage`, `PaletteActionFailedMessage`,
  `TransferCancelRequestedMessage`, `ConnectionListChangedMessage`,
  `OpenS3LocationRequest`, `OpenAthenaTableRequest`,
  `OpenGlueTableRequest`, `CopyTableReferenceRequest`, and
  `ServiceOperationFailedMessage`. Recovered service exceptions use the last
  envelope to reach `RootVM`'s redacted durable-log boundary without coupling
  service VMs to logging infrastructure.

Cross-service navigation stays service-neutral. `OpenAthenaTableRequest` and
`OpenGlueTableRequest` carry a `TableRef` containing catalog, database, table,
connection name, and region; the Athena request may add a validated snapshot
ID. `app.py` resolves the exact connection, rejects region drift, and snapshots
the outgoing Glue/Athena state for rollback. `ServiceNavigation` supplies handoff
serialization and ownership, and delegates adoption to `RootVM`.
App supplies the destination's UI publication operations.

For an Athena destination, the `AthenaPageVM` publishes the exact quoted `SELECT * FROM "database"."table" LIMIT 5` immediately after mount. This happens before awaiting remote Athena setup. A snapshot request adds `FOR VERSION AS OF <snapshot-id>` before the limit. The query VM keeps its VMx
Run command disabled while the exact workgroup, catalog, and database context
is resolving.

`AthenaClient` sends that selected catalog and database through
`QueryExecutionContext`, and categorized start-query validation failures cross
the runner as fixed redacted domain errors. Athena receives the generated SQL
in the editor but does not execute it automatically. For S3,
`OpenS3LocationRequest` carries the
exact connection, region, URI, pane, and reveal-object intent.

The Results VM
reloads an execution and publishes only when it succeeded, belongs to the
active context, and has a valid `s3://` output location. Missing, malformed,
ambiguous, or stale identities stop at an advisory; VMs never import UI code.

`CopyTableReferenceRequest` carries one exact `TableRef` to the composition root. The root updates `TableClipboardVM` and hands the identifier to the app's clipboard writer. The writer's toast states which channel actually accepted it. Palette eligibility is VM-owned state: the palette projects global commands
and only commands whose declared service IDs include the active service.

Key bindings and commands follow the same separation. Views route through
action IDs and `BindingResolver`; service-neutral VM messages handle
cross-service requests. Keep new keyed actions in `KeymapStore` and
`ActionRegistry` together. Palette-only commands such as
`glue.open_s3_location` and `athena.open_result_location` belong in
`ActionRegistry` and the curated palette, but do not need a default key. The
Glue table and snapshot Athena handoffs are keyed, palette-visible actions:
keyboard, palette and button entry points dispatch their registered action IDs
before the VM publishes the typed request. Textual checks App-level priority
bindings before a modal's own bindings, so `AwsTuiApp._consumed_by_modal`
forwards the supported actions to the active modal and consumes the keys when
the modal has no handler ([Keybindings §4](keybindings.md#4-modal-forwarding-for-enter-escape-and-arrow-keys)).

Cross-service and shared-chrome messages use the `MessageHub`. VMs subscribe directly where they own the reaction. Widgets use `HubSubscriberMixin` when a view must consume hub traffic. Local VM-to-view updates use each VM's
`on_property_changed` observable instead of the global hub. Widget-owned
subscriptions are disposed on unmount, and VM-owned subscriptions are disposed
with the VM lifecycle.

## 5. Testing pyramid
| Tier | Source | What it proves |
|---|---|---|
| Unit | `tests/unit` | VM, domain, infra behavior; isolated local I/O only, with no external services |
| Snapshot | `tests/snapshot` | View rendering against golden SVGs per theme × screen-state combination, plus paired content-presence guards that reject blank-but-valid output |
| Integration (in-process) | `tests/integration` | Full-app smoke + regression flows (app pilot, modal forwarding, multi-select, source swap, settings nav-page toggle, expired-SSO probe, etc.) |
| E2E | `tests/e2e` | User journeys: journeys 1 and 5-9 drive the app with a pilot; journeys 2-4 (copy, connection switch, interrupted journal) run below the app on view models and the transfer journal |
| Docs | `tests/docs` | Documentation contracts: executed examples, generators, links and ledger parity |
| Minimum runtime | `tests/minimum_runtime` | Runtime smoke coverage at the declared direct dependency floors |
| Integration (S3-compatible) | `-m integration` | Adobe S3Mock via testcontainers (opt-in) |

Counts change as coverage grows, so they are not restated here. Recount any
tier by collecting it:

```bash
uv run pytest tests/unit --collect-only -q | tail -1
uv run pytest --collect-only -q | tail -1          # default tiers together
uv run pytest -m integration --collect-only -q | tail -1
find tests/snapshot/__snapshots__ -name '*.raw' | wc -l
```

The ten built-in themes are pinned by snapshot goldens in
`tests/snapshot/__snapshots__/`. Count the suites with
`find tests/snapshot/__snapshots__ -mindepth 1 -maxdepth 1 -type d | wc -l`.
Pair every new widget snapshot with a content-presence guard test, so that a
visually plausible blank rendering cannot pass.

Re-record goldens with
`uv run pytest tests/snapshot --snapshot-update`, then review the goldens diff.
The manual hosted check runs the snapshot tier on Python 3.12 on Ubuntu and
macOS to detect platform-specific rendering drift, so record goldens on
Python 3.12. Hosted checks are manual-only; run the applicable snapshot tests
locally.

Run the default tiers (unit, snapshot, e2e, in-process integration, docs and
minimum runtime) with `uv run pytest`; the docs tier needs the `docs` dependency group. Opt into the S3-compatible tier with
`uv run pytest -m integration` — it spins up a container, which the
default `addopts` filter excludes (`-m 'not integration'`).

## 6. Layer-rule check
`scripts/check-layers.sh` parses Python imports with `ast` across six subfolders: the five layers' `ui`, `vm`, `services`, `domain` and `infra`, plus `demo`. It resolves relative imports to absolute module names and matches them against the banned-import rules inlined in the script. For `from package import name`, it also checks `package.name`, because the name can be a module.
Modules at the `src/aws_tui/` top level, including the composition root and `app.py`, are not inspected.

## 7. Where to start reading the code

1. `src/aws_tui/composition.py` — see how everything wires.

2. `src/aws_tui/vm/root_vm.py` — top of the VM tree.

3. `src/aws_tui/vm/file_manager/dual_pane_vm.py` — the first concrete
    page VM (S3 service hosts it).
    `src/aws_tui/vm/emr_serverless/page_vm.py::EmrServerlessPageVM` —
    another concrete page VM; a richer pattern
    that orchestrates five child VMs (`ApplicationsVM`,
    `JobRunsVM`, `JobRunDetailVM`, `JobRunLogsVM`, `DashboardVM`). Its three independent
    pollers are Textual intervals in `ui/widgets/emr_serverless/page.py`.

4. `src/aws_tui/services/s3/service.py` — the first concrete service
    in v0.7.0; pattern for future ones.
    `src/aws_tui/services/emr_serverless/service.py` uses the richer per-service
    subtree pattern (dedicated domain client + VM subtree + UI
    widget tree).
    `src/aws_tui/services/glue/service.py` follows the same factory
    lifecycle for an AWS-only, read-only three-view page and retains
    validated selection identifiers per connection name and region.

    S3 owns independent sources for each pane. Single-context AWS services use `RootVM`'s active connection and are rebuilt as a whole when their source changes.
    `src/aws_tui/services/athena/service.py` is the corresponding query-service
    reference: it composes an Athena client, read-only SQL policy, and a fresh
    `AthenaPageVM` per AWS connection.

    Glue composes its own contextual Athena
    client for `IcebergInspector`; it does not reuse the mounted Athena VM.

5. `src/aws_tui/domain/cross_fs.py` — the engine that moves bytes
    between any pair of `FileSystemProvider`s.

6. `src/aws_tui/ui/widgets/` — pure Textual widgets; per-VM smoke
    tests in `tests/unit/ui/`.

7. `src/aws_tui/vm/nav_menu_vm.py` + `src/aws_tui/ui/widgets/nav_menu.py` —
    the left-rail nav: services list on top, Settings docked at the
    bottom (`NavRow` widgets in two `Vertical` containers).

8. `src/aws_tui/vm/settings/settings_vm.py` +
    `src/aws_tui/ui/widgets/settings_view.py` — the in-app Settings
    page (built per-mount, not as an `AppContext` singleton). The lifecycle
    amendment is in the Settings-as-nav-page design spec,
    `docs/superpowers/specs/2026-06-20-settings-as-first-class-nav-page-design.md`
    in the repository.
