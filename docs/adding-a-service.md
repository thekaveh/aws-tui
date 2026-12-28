# Adding a New Service

> The current tree ships `s3`, `emr-serverless`, `glue`, and `athena`.
> Glue and Athena are linked by immutable table-navigation messages.
> EMR includes the read-only browser, job-run logs, and clone-job-run modal.
> This page is the pattern for the next services (EC2, IAM, Lambda, ...).
>
> S3 is the simplest reference. The others add a domain client, a view-model
> subtree, a widget tree and service-specific dialogs. Read
> `src/aws_tui/services/emr_serverless/`, `src/aws_tui/services/glue/` and
> `src/aws_tui/services/athena/` alongside `s3/`.

aws-tui's service-plugin spine keeps service construction additive: a
new folder under `src/aws_tui/services/<name>/` and one registration
call in `composition.py`. The app shell is not additive yet. It still owns the view factory: `build_service_view` routes each service ID to its widget and raises for an unknown ID. Every new service needs a branch there until the planned service-owned view-factory contract lands. Workspaces, bookmarks, credential recovery, palette navigation and default focus also match service IDs in fixed tables. Step 5 in §2 lists them.

## 1. The `Service` protocol
Declared in `src/aws_tui/vm/services_protocol.py`, re-exported from
`src/aws_tui/services/__init__.py`:

```python
from typing import Any, Protocol
from aws_tui.infra.connection_resolver import Connection

class Service(Protocol):
    descriptor: ServiceDescriptor  # id, label, icon

    def supports(self, connection: Connection) -> bool:
        """True if this service can run against the given connection."""

    def build_vm(self, connection: Connection) -> Any:
        """Construct the service's content VM tree for this connection."""
```

Concrete services declare `descriptor` as a `ClassVar`, so the registry can
introspect it without instantiating. The protocol does not require `ClassVar` or
`@staticmethod`. `build_vm` is structurally typed as `-> Any` on the protocol. Thus, the `vm/` layer never has to import `vmx.ComponentVM` just to spell the bound. Concrete services return whatever VMx VM they actually host (`S3Service.build_vm` returns `DualPaneVM`, see the §2 template below). `ContentHostVM` only
needs a `construct → destruct → dispose` surface.

The protocol declares only `supports` and `build_vm`. Credential recovery,
workspaces and bookmarks also call service methods that the protocol does not
declare. Step 5 in §2 lists them.

## 2. Steps
1. **Create the folder.**

    ```
    src/aws_tui/services/<name>/
        __init__.py
        service.py    # implements the Service protocol
    ```

2. **Implement `Service`** in `service.py`.

    ```python
    from typing import ClassVar
    from aws_tui.vm.services_protocol import ServiceDescriptor
    from aws_tui.infra.connection_resolver import Connection
    from aws_tui.infra.aws_session import AwsSession
    from aws_tui.services.mutation_policy import MutationCheckFactory, protect_remote

    class EC2Service:
        descriptor: ClassVar[ServiceDescriptor] = ServiceDescriptor(
            id="ec2",
            label="EC2",
            icon="EC2",
        )

        def __init__(
            self,
            *,
            aws_session: AwsSession,
            mutation_check_factory: MutationCheckFactory | None = None,
            # Add the other constructor arguments your service needs.
        ) -> None:
            self._aws_session = aws_session
            self._mutation_check_factory = mutation_check_factory

        @staticmethod
        def supports(connection: Connection) -> bool:
            return connection.kind == "aws"  # EC2 isn't S3-compat

        def build_vm(self, connection: Connection) -> ComponentVM:
            client = protect_remote(
                EC2Client(self._aws_session, connection),
                connection,
                self._mutation_check_factory,
            )
            # InstancesPaneVM and EC2Client stand in for your service's own classes.
            return InstancesPaneVM(client)
    ```

    `protect_remote` wraps the bound client in `GuardedRemote`
    (`domain/mutation_guard.py`). The guard applies
    [connection protection](connections.md#9-connection-protection) before a
    call that starts or changes remote state. It checks only the method names in
    `GuardedRemote._MUTATIONS`; every other call passes through unchecked. Cancellation (`stop_query`,
    `cancel_job_run`) is deliberately outside that set. If
    the client adds a method that changes remote state, add its name to that set.

    The service rail renders `descriptor.label` for service rows. The `icon`
    field remains reserved descriptor metadata; Settings is the current
    exception and renders its gear icon to keep the rail narrow. Do not choose
    an emoji or assume terminal cell width as part of a service's navigation
    contract.

3. **Register** in `src/aws_tui/composition.py` (near the existing
   `s3_service = S3Service(...)` block):

    ```python
    ec2_service = EC2Service(
        aws_session=aws_session,
        mutation_check_factory=mutation_check_factory,
        ...,
    )
    registry.register(cast("Service", ec2_service))
    ```

    Pass the shared `mutation_check_factory`, as every shipped service does.
    Without it, the guard reads the protection setting only once, when
    `build_vm` runs.

    Also add the class to `service_definitions()` and to the
    `ServiceDefinition` union in the same file. That list feeds the
    `--service` choices and launch validation. Launch validation calls
    `supports(connection)` on the class itself, so `supports` is a
    `@staticmethod` in the template and in every shipped service.

4. **Add app-shell view routing.** `build_service_view(...)` in
   `ui/widgets/service_view_factory.py` maps `s3` to `DualPane`,
   `emr-serverless` to `EmrServerlessPage`, `glue` to `GluePage` and `athena`
   to `AthenaPage`. It raises `ValueError` for any other ID, so add a branch
   for the new service, also when it returns a `DualPaneVM`. Both app mount
   paths and credential recovery call this function, so one branch serves
   them all.

5. **Add the service ID to the app-shell routes.** These functions match
   service IDs in fixed tables and branches. Each row names one route, what to
   add, and what breaks without it. **Required** rows break the feature for the
   new service; **optional** rows matter only for the feature named in the row.

   **Navigation and workspaces**

   | Location | Add | Without it | Required |
   |---|---|---|---|
   | `SELECTORS` and `SERVICES` in `domain/navigation_workspace.py` | the service ID | saving a workspace or a bookmark raises `WorkspaceError("invalid")` | required |
   | Page-VM map in `capture_workspace`, service map in `_navigation_service` and page-VM map in `resolve_service_target` (`workspace_restore.py`, `vm/workspace_navigation.py`) | the page or service class, in the `isinstance` tuple and the `NavigationService` union | capture and restore raise `WorkspaceError("invalid")` | required |
   | `isinstance` branch in `resolve_service_target` | the service's selectors | the final `else` treats the page as an EMR Serverless page | required |
   | Scope loop `("athena", "glue", "emr-serverless")` in `capture_workspace` | the service ID | a saved workspace does not keep the service's sources | required |
   | Service methods `navigation_targets`, `install_navigation_targets` and `build_navigation_vm` | the methods; `build_navigation_vm` returns a `RecoveryServiceVM` | workspaces and bookmarks cannot target the service | required |
   | `_NAVIGATION_KEYS` (`vm/service_source_vm.py`) | an entry for each navigation field | `navigation_targets` returns no targets, and `navigation_seed` raises `WorkspaceError("invalid")` | required |
   | `remember_navigation_scope` call in the page VM | the call | a saved workspace drops a visited source that has no selected resource | optional |

   **Credentials and sources**

   | Location | Add | Without it | Required |
   |---|---|---|---|
   | `_SOURCE_SERVICE_IDS` in `app.py` | the service ID | **Retry active source credentials** shows "No active remote source is available to retry." | required |
   | `AwsTuiApp._discovery_source_candidates` | the service ID | the command palette offers no source choices | required |
   | `AwsTuiApp._refresh_source_for_credential_recovery` and `_stage_service_credential_recovery` | a branch in each | **Retry active source credentials** shows "No open pane uses this source; reopen it to retry." | required |
   | `AwsTuiApp._service_recovery_retained_state` and `build_recovery_vm(connection)` on the service | a branch, and the method, which returns a `RecoveryServiceVM` | credential recovery fails for the service | required |

   **Keys, focus and the palette**

   | Location | Add | Without it | Required |
   |---|---|---|---|
   | `service.open.<id>`: the `service.open` loops in `AwsTuiApp.__init__` and `_discovery_unavailability`; an `ActionSpec` in `vm/chrome/action_catalog.py`; a default key in `KeymapStore.DEFAULT_BINDINGS` (empty for none) | each one | the palette has no working **Go to** entry for the service | required |
   | `AwsTuiApp.focus_active_service_pane` | a branch | Enter on the service's rail row does not focus the default pane | required |
   | `_move_cursor` (Up, Down), `action_descend` (Enter), `_cycle_focus` (Tab, Shift+Tab); `_project_focus_slot` if the page adds focus slots | a branch for a page type outside Glue, Athena, EMR and the dual pane | these keys do not reach the page | required |
   | `action_ascend` (Backspace), `action_refresh` (`r`), `action_modal_left_or_ascend` and `action_modal_right` (Left, Right) | a branch, only when the page uses these keys | the page does not respond to them | optional |
   | `_readiness_disabled`, `_discovery_can_descend`, `_discovery_origin_owned` and `on_descendant_focus` | a branch, when the page has its own action readiness | palette and hint routes match the wrong page type | optional |

   **Scoped overview**

   | Location | Add | Without it | Required |
   |---|---|---|---|
   | `_prepare` in `overview_navigation.py` | a branch, for a service with scoped-overview entries | its entries are unavailable | optional |

   Up, Down, Enter, Tab, Shift+Tab and Backspace are App priority bindings, so the
   page's widgets never receive these keys. `AwsTuiApp` forwards them by page type.

6. **Reuse existing VM families** where possible:
    - For storage-like services (lists with hierarchy), the file-manager VMs in `vm/file_manager/` work as-is. Write a new `FileSystemProvider` and reuse `PaneVM` + `DualPaneVM`. See `src/aws_tui/domain/filesystem.py` for the protocol, and §3 / §4 of the original design spec (`docs/superpowers/specs/2026-06-13-aws-tui-design.md` in the repository) for the architectural shape.
    - For flat resource lists (EC2 instances, IAM users): write a new
      `ListPaneVM` under `vm/<service>/` and a corresponding widget
      family under `ui/widgets/<service>/`.
    - Reuse `ServiceSourceHeader` and `ContextPicker` for shared source and
      context controls, and `ServiceTabStrip` for a one-stop segmented view
      selector. `ContextPicker` and specialized wrappers such as EMR's
      `ApplicationPicker` must compose `OverlayOptionList`, retain their compact
      trigger footprint while open, and leave parent and sibling regions
      unchanged.

      Keep that transient overlay geometry in the Textual view.
      Extend `FocusCoordinatorVM` instead of creating another focus authority.
      Add an enclosing context frame only when multiple dependent controls form one coherent region. A standalone source control does not require a second frame.

7. **Layer rules.** Services live one layer above domain, so they may
    import from `domain/`, `infra/`, and any `aws_tui.vm` module. That
    includes the service's own VMs in `vm/<service>/`,
    `vm/service_source_vm.py`, and the file-manager VMs in
    `vm/file_manager/` for storage-like services that reuse
    `PaneVM`/`DualPaneVM`. `scripts/check-layers.sh` bans imports from
    `ui/` (no Textual widget imports), from Textual itself, and from
    `aws_tui.demo`.
    See §3 below for the full cheat-sheet.

8. **Tests.** Add unit tests under `tests/unit/services/<name>/` and,
    if your service touches AWS, integration tests under
    `tests/integration/test_<name>_*.py`. Use a modeled fake for deterministic
    behavior and a vendor container only where an independent implementation
    materially strengthens the contract. Run the commands in
    [Testing pyramid](architecture.md#5-testing-pyramid).

9. **Update docs.** Add any vendor / API quirks to
   `docs/connections.md`. Update the Capabilities list in the README (section 1).

10. **Commands, palette, and cross-service state.** Declare service-specific
   action IDs in `HintLegendVM`, including compact labels, complete shortcut /
   effect / execution / prerequisite tooltip metadata, and deterministic
   fitting priorities. The Commands pane remains one content row; reserve the
   protected `[:] more` command-palette hint and `[q] quit` at narrow widths,
   while hidden actions remain bound and palette-visible.

    Publish immutable
    typed requests for app-level cross-service state; the composition root owns
    delivery and Textual integration. Buttons, keys, and palette entries must
    dispatch the same registered action rather than calling a VM through a
    separate path.

For cross-service links, publish an immutable VM message carrying plain
identifiers and source identity. The app composition root resolves the
destination connection and owns `RootVM` switching plus Textual mounting. `OpenS3LocationRequest` carries connection, region, URI, pane, and reveal
intent. `OpenAthenaTableRequest` and `OpenGlueTableRequest` carry a shared
`TableRef`; the Athena request may add a non-negative snapshot ID.

`app.py`
rejects missing connections or region mismatches, serializes table handoffs,
and reuses registered service factories. Do not pass clients, VMs, widgets,
raw SDK responses, or credentials in cross-service messages. A navigation handoff may prefill destination state, but it must document whether it executes or mutates anything. Glue's `Shift+Q` and `Shift+V` actions prefill bounded Athena SQL and do not execute it.

## 3. Layer rules cheat-sheet for services
A service module **may** import from:

- `aws_tui.infra.*` (aws_session, config_store, log_sink, …)
- `aws_tui.domain.*` (filesystem, journal, …)
- `aws_tui.vm.services_protocol` (Service, ServiceDescriptor,
  ServiceRegistry) — re-exported as `aws_tui.services.*`
- `aws_tui.vm.messages` (for pushing on the hub)
- `aws_tui.vm.file_manager.*` (the public VMs — `PaneVM`,
  `DualPaneVM`, etc. — for storage-like services that reuse the
  file-manager scaffolding; see `services/s3/service.py` for the
  pattern that composes `DualPaneVM(left=PaneVM(S3FS),
  right=PaneVM(LocalFS))`).
- Any other `aws_tui.vm.*` module, including the service's own VMs in
  `aws_tui.vm.<service>.*` and `aws_tui.vm.service_source_vm`.
- `vmx.*`

A service module **may not** import from:

- `aws_tui.ui.*` (no Textual widget code)
- `textual.*` directly
- `aws_tui.demo.*` (the composition root opts into demo fakes)

These bans are enforced by `scripts/check-layers.sh`.

## 4. Future: entry-point discovery
v1.1 promotes the registry to
`importlib.metadata.entry_points(group="aws_tui.services")` so third-
party packages can ship services without forking. The same `Service`
protocol applies.

## 5. Reference: the shipped services

### 5.1. S3
`src/aws_tui/services/s3/service.py` is the first concrete service. Read its
`S3Service` implementation end to end:

- `descriptor` declares `id = "s3"`, label `"S3"`, and retained icon
  metadata. The service rail renders the label, not the icon.
- `supports()` accepts both `aws` and `s3-compatible` connections.
- `build_vm(connection)` composes
  `DualPaneVM(left=PaneVM(S3FS), right=PaneVM(LocalFS))` each call.
- An optional `s3_fs_factory` test hook lets unit tests swap S3FS
  for `InMemoryFS` so no AWS calls leak in CI.
- The constructor takes a required `hub` keyword argument. Composition passes
  the application `MessageHub` when it builds the service, so there is no
  late-binding step.

### 5.2. EMR Serverless
`src/aws_tui/services/emr_serverless/service.py` is the second
shipped service and demonstrates the richer per-service pattern:

- `descriptor` declares `id = "emr-serverless"`, label `"EMR"`, and retained
  fire-icon metadata. The service rail renders `"EMR"`; the icon does not
  define service-row width or alignment.
- `supports()` is AWS-only (`connection.kind == "aws"`).
- Domain client lives at `domain/emr_serverless.py` (async
  `EmrServerlessClient` facade over `aioboto3` with a dedicated
  `_map_boto_error` adapter). Its read-only verbs include
  `list_applications`, `list_job_runs`, `get_job_run` and
  `get_dashboard_for_job_run`. Two calls change AWS state: `start_job_run`
  (clone and new job), and `cancel_job_run`, which is deliberately outside the
  protection guard.
- VM subtree at `vm/emr_serverless/` (`EmrServerlessPageVM`
  orchestrates `ApplicationsVM` + `JobRunsVM` + `JobRunDetailVM` +
  `JobRunLogsVM` + `DashboardVM`; `JobRunCloneVM` sits alongside, instantiated
  per modal-mount). VMx owns lifecycle, commands, observable state, paging and
  modal results; Textual owns focus and rendering.
- `EmrServerlessLogsClient` in `domain/emr_logs.py` reads the selected run's
  monitoring objects through S3 and CloudWatch.
- UI widget tree at `ui/widgets/emr_serverless/`
  (`ApplicationPicker` + `JobRunsPane` + `JobRunDetailPane` +
  `JobRunLogsPane` + `EmrServerlessPage` composer +
  `JobRunCloneModal` + `LogFilterModal`). `ApplicationPicker` uses the shared
  screen-overlaid option list, so opening or closing it leaves the runs, detail,
  and logs regions unchanged.
- Three independent production `set_interval` pollers (apps 60 s /
  runs 60 s with 6:1 cadence decay while no run is active /
  detail 30 s with terminal-state suppression). Demo mode
  uses shorter 30 s / 30 s / 5 s cadences so sample data feels live.
- **Service-specific modal pattern.** `JobRunCloneModal` is pushed with
  `app.push_screen_wait`, so the page awaits its result. When EMR is mounted, `app.py::action_copy` sends `c` to
  the EMR clone path instead of the file-pane copy. The `c` binding is not a
  priority binding: `ui/bindings.py::_binding_priority` lets a bare printable
  key reach a focused text field first. `Tab` and the arrow keys are priority
  bindings, and the app routes them to the EMR page in the same way.
- **Service-specific actions.** `KeymapStore.DEFAULT_BINDINGS` adds the
  default key (``"emr.clone": ("c",)``). ``_SERVICE_ACTIONS["emr-serverless"]``
  in `vm/chrome/hint_legend_vm.py` lists the action id, and
  ``_ACTION_LABELS["emr.clone"] = "clone"`` gives its label in the Commands
  strip. A key that reuses another action's key also needs an entry in
  `KeymapStore.APPROVED_ALIAS_PAIRS`, as `emr.clone` shares `c` with
  `pane.copy`. Add the pair to the copy in `tests/unit/infra/test_keymap_store.py`
  too; a test requires both to match the default key collisions.
- **Verification.** Unit tests cover poller cadence, stale-target rejection,
  clone validation, provider errors, bounded discovery and bounded log
  streaming. Snapshot and end-to-end tests cover selectors, focus order,
  master-detail behavior, modal submission and log filtering. The
  [Consumed Contract Ledger](contract-ledger.md) records the exact AWS
  operations and the pinned SDK model.

### 5.3. AWS Glue
`src/aws_tui/services/glue/service.py` is the third shipped service and
the compact read-only page reference:

- `descriptor` declares `id = "glue"` and `supports()` accepts only
  AWS connections.
- `GlueService` composes `GluePageVM` from Catalog, Jobs, Crawlers and Iceberg
  VMs. VMx token-paged compositions own AWS continuation tokens, and the app
  message hub carries typed cross-service requests. The service and VMs depend
  on domain protocols rather than Textual widgets.
- Every `build_vm(connection)` returns a fresh `GluePageVM`; the
  long-lived service retains only `ServiceSelectionStore`, keyed by
  service id, connection name, and region.
- `domain/glue.py` owns boto response mapping and pagination for
  databases/tables/partitions/statistics, jobs/runs, and crawlers.
  Raw boto responses never enter the VM or view layers.
- `vm/glue/` separates Catalog, Jobs, and Crawlers behavior; the
  Textual tree lives under `ui/widgets/glue/`. `GlueCatalogVM` additionally
  owns `GlueIcebergVM`; it binds only when `TableDetail.table_format` is
  `ICEBERG`.
- `glue_client_factory` injects profile-keyed in-memory clients for
  tests and demo mode without changing production composition.
- `_ContextualIcebergInspector` revalidates a remembered enabled Athena
  workgroup in the same connection and region, then constructs
  `IcebergInspector` with a matching `QueryContext`. Each metadata tab is
  loaded independently, so one denied or malformed metadata table does not
  erase successful siblings.
- The selected table's S3 handoff is an immutable message, not a
  service-to-service import. Its app subscriber resolves the exact
  connection name, verifies the region, rebuilds S3 through `RootVM`,
  navigates the requested pane, and focuses it.
- `Shift+Q` opens a visible selected table in Athena with exact quoted
  `SELECT * ... LIMIT 5` SQL. `Shift+V`, the corresponding palette entry, and
  the Iceberg arrow button open a visible selected snapshot with
  `FOR VERSION AS OF <snapshot-id>`. Both actions use the same registered action
  and typed request path, preserve exact source identity, and never execute the
  generated query.
- **Verification.** Contract tests validate every consumed Glue and Athena
  operation against the locked botocore model. Unit, snapshot, integration and
  end-to-end tests cover paging, stale-source rejection, partial failures,
  focus order and all handoffs.

### 5.4. Amazon Athena
`AthenaService` in `src/aws_tui/services/athena/service.py` is the
query-service reference:

- `descriptor` declares `id = "athena"`; `supports()` accepts only AWS
  connections. A `build_vm(connection)` call makes a fresh `AthenaPageVM`,
  while `ServiceSelectionStore` retains only connection- and region-scoped
  UI selections.
- `domain/athena.py` performs one paginated AWS request at a time. It maps workgroups, catalogs, databases, tables, query history/detail, runtime statistics, result pages, named queries, and prepared statements. It owns
  the `start_query_execution` / `stop_query_execution` boundary; views and
  VMs never receive raw boto responses.
- `domain/sql_policy.py` parses one Athena-dialect statement before dispatch.
  It accepts `SELECT` roots and set operations (including `VALUES` operands),
  the implemented bounded `SHOW` and `DESCRIBE` forms, and non-`ANALYZE`
  `EXPLAIN` of an allowed statement. Standalone `VALUES` is rejected. The
  parser is defense in depth, not an authorization system.
- `vm/athena/` separates Query, History, Results, and Saved behavior; the
  Textual widget tree lives in `ui/widgets/athena/`. A result-to-S3 handoff is
  an `OpenS3LocationRequest` carrying the execution's exact connection and
  region, not an Athena-to-S3 import.
- `AthenaPageVM.open_table(...)` discovers the exact catalog/database in
  bounded pages, updates context, and inserts a quoted `SELECT * ... LIMIT 5`
  statement. A snapshot request adds `FOR VERSION AS OF <id>`. It never
  executes the generated SQL. `open_table_in_glue()` publishes
  `OpenGlueTableRequest` only when the current read-only SQL exposes one
  unambiguous table reference.
