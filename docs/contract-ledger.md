# Consumed Contract Ledger

This ledger records external contracts that aws-tui consumes and the pinned
versions checked during maintenance. It is not a replacement for tests; it is a
durable map of the real upstream surfaces that mocks and adapters must track.
Each dated pass records the pins checked on that date;
[§20](#20-2026-11-09-dependency-maintenance-pass) holds the current pins;
`uv.lock`, `pyproject.toml` and the workflow files are the authority.

## 1. 2026-07-01 maintenance pass

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| `aioboto3.Session().client("s3", ...)` via `S3FS` and S3Mock seed scripts | `aioboto3==15.5.0`, `aiobotocore==2.25.1` from `uv.lock` | Async S3 client creation accepts botocore `Config`, `endpoint_url`, and `verify`. Production consumes `ListBuckets`, `ListObjectsV2`, `HeadObject`, `GetObject`, `PutObject`, `CopyObject`, `DeleteObject`, `DeleteObjects`, multipart upload, and abort operations. | Source trace through `src/aws_tui/domain/s3_fs.py`, `src/aws_tui/services/s3/service.py`, and `scripts/test-services/s3/seed.py`; focused unit coverage includes partial batch-delete failures and TLS propagation; the Docker-backed tier exercises nine flows against an independent S3-compatible implementation. |
| Boto credential/profile and S3-compatible options | `boto3==1.40.61`, `botocore==1.40.61` from `uv.lock` | Production creates clients through aioboto3 and configures botocore profiles, regions, endpoint URLs, path-style addressing, TLS verification, six total adaptive attempts, 10-second connect timeouts, 60-second read timeouts, and temporary session tokens. Startup follows botocore's `AWS_DEFAULT_PROFILE` then `AWS_PROFILE` precedence and uses `AWS_DEFAULT_REGION` after connection/profile regions. `AWS_CONFIG_FILE` and `AWS_SHARED_CREDENTIALS_FILE` override expanded shared-file paths. Direct `boto3` consumption is transitive/test tooling rather than a production import. | Source trace through `src/aws_tui/infra/aws_session.py`, `src/aws_tui/infra/connection_resolver.py`, and S3 provider construction; config parsing rejects invalid string and boolean shapes before values reach botocore. Environment precedence and path overrides have integration coverage. |
| EMR Serverless client and log-discovery contracts | `botocore==1.40.61` service model, EMR Serverless API `2021-07-13`, and AWS EMR Serverless logging documentation | Operations `ListApplications`, `ListJobRuns`, `GetJobRun`, and `StartJobRun`; consumed request fields `applicationId`, `jobRunId`, list-valued `states` (up to eight values), `maxResults=50`, and `nextToken`; response fields `applications`, `jobRuns`, `jobRun`, and pagination `nextToken`; `ApplicationState` and `JobRunState` enums. S3 log discovery accepts retry prefixes (`attempts/<n>`), Spark driver and `SPARK_EXECUTOR/<id>` paths, Hive `HIVE_DRIVER` and `TEZ_TASK/<id>` paths, and active or rotated stdout/stderr gzip objects. Discovery fails closed above 100 S3 pages or 200 classified files before the list becomes VM and widget state. The application supplies a stable per-intent `clientToken` for `StartJobRun` (see the idempotency entry below). | Installed botocore model introspection, AWS's public S3 logging layout, and source trace through `src/aws_tui/domain/emr_serverless.py`, `src/aws_tui/domain/emr_logs.py`, and `src/aws_tui/services/emr_serverless/service.py`; request-shape and log-layout tests cover mapping, pagination and collection ceilings, retries, worker identity, rotation, detail/log panes, clone-from-run, and bounded streaming. |
| AWS Glue read contracts | `botocore==1.40.61` service model, Glue API `2017-03-31` | Operations `GetDatabases`, `GetTables`, `GetTable`, `GetPartitions`, `GetColumnStatisticsForTable`, `GetJobs`, `GetJobRuns`, `GetCrawlers`, `GetCrawler`, `GetCrawlerMetrics`, and `GetTags`, plus STS `GetCallerIdentity` for crawler tag ARNs; Glue pagination tokens and optional response fields are normalized into immutable domain values. | Installed botocore model introspection against the locked environment; source trace through `src/aws_tui/domain/glue.py` and `src/aws_tui/services/glue/service.py`; mapper, paginator, error, VM, integration, demo, and snapshot tests cover the shipped read-only views. |
| Single-context AWS service source identity | Internal `ServiceSourceContext` / `RootVM` contract | EMR, Glue, and Athena use a bordered selector for the active AWS connection's name, optional distinct profile, and region; remembered selections are scoped by service id, connection name, and region. `Shift+S` rebuilds the active service under the next supported AWS connection, while `Shift+A` cycles the EMR application. Service-level `AccessDenied` is not a connection-reachability signal. `OpenS3LocationRequest` carries the exact connection name and region; the app rejects missing identities or region drift instead of substituting another profile. | `tests/unit/vm/test_service_source_vm.py`, message tests, EMR/Glue/Athena integration coverage, source-header snapshots across shipped themes, and E2E source-switch/S3-handoff journeys verify identity rendering, scope isolation, key routing, remount behavior, and cross-service identity preservation. |
| Textual app/runtime API | `textual==8.2.8` from `uv.lock` and the exact runtime requirement | App launch, bindings, modal/screen stack, widgets, pilot tests, and snapshot rendering. Compatibility code is isolated to Textual 8.2.8 behavior: priority binding replacement touches `_bindings.key_to_bindings`, app crash recovery overrides `_handle_exception`, and the content-host mount boundary interprets lifecycle tracebacks rooted in `_pre_process`. | Full integration/snapshot tests exercise startup, priority bindings, lifecycle recovery, modal controls, focus cycling, settings, themes, and demo mode. The installed 8.2.8 source was inspected; supporting another Textual release requires an explicit adapter re-audit before broadening the pin. |
| VMx view-model helpers | `vmx==3.1.0` from `uv.lock` | VM lifecycle, observable state, message protocol, command disposal, and form/composite/dialog/pagination helper contracts referenced by the VM layer and docs. | Import-level compatibility smoke plus focused VM tests against the locked environment; this branch also records the VMx 3.1.0 adoption audit and keeps larger adapter replacements deferred behind that report. |
| SQL parsing and Iceberg identifier extraction | `sqlglot==30.14.0` from `uv.lock` | Public `parse` and `parse_one` entry points with the Athena dialect, AST traversal, statement classification, and quoted table-identifier extraction. | Source trace through `src/aws_tui/domain/sql_policy.py` and `src/aws_tui/domain/iceberg.py`; SQL-policy and Iceberg suites cover accepted read-only forms, rejected mutations, complexity bounds, and identifier quoting. |
| Config, path, and secret-storage helpers | `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.11.0` from `uv.lock` | OS keychain get/set/delete behavior, TOML serialization for `config.toml`, and platform-native config/cache path resolution with legacy fallback directories. Production Settings saves store only `keychain:<service>` references in TOML; key material stays in the OS-backed keyring. Atomic edits alternate between two bounded revision slots and publish the newly written service reference before deleting the superseded secrets. Legacy static entries remain readable and migrate when edited; no first-run credential form is currently shipped. | Source trace through `src/aws_tui/infra/keychain.py`, `src/aws_tui/infra/config_store.py`, `src/aws_tui/infra/paths.py`, and `src/aws_tui/vm/settings/s3_connections_vm.py`; unit coverage exercises keyring CRUD, rollback, resolver integration, strict TOML parsing, private permissions, and platformdirs behavior. |
| Python package build backend | `hatchling==1.31.0` from `uv.lock`; `build-system.requires` constrained to `hatchling>=1.31.0,<2` | PEP 517 wheel/sdist build behavior, package metadata, and version-file inclusion. | Build backend installed in the locked dev environment; CI and release run `uv build --no-build-isolation` so artifacts do not resolve an untracked hatchling version at build time. |
| GitHub Actions CI/release/publish workflow | Workflow refs at the 2026-07-01 pass: `actions/checkout` v4, `astral-sh/setup-uv` v8.3.2, `actions/upload-artifact` v7, `actions/download-artifact` v7, `pypa/gh-action-pypi-publish` v1, `peter-evans/create-pull-request` v6, `actions/configure-pages` v5, `actions/upload-pages-artifact` v3, and `actions/deploy-pages` v5.0.0; `uv==0.11.19` | Checkout, pinned uv installation, CI/build artifact upload, release artifact download, Sigstore/OIDC PyPI publishing, TestPyPI rehearsal, GitHub Release asset upload, Homebrew tap PR creation, and Pages build/deploy. | Historical workflow source review. These refs are superseded; the workflow files (`.github/workflows/*.yml`) are the authority for current pins, which [§20](#20-2026-11-09-dependency-maintenance-pass) records. |
| Pre-commit hooks | Immutable refs resolved on 2026-08-02: `pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`), `ruff-pre-commit@39d9ac5938dadb73df0564a45f163e25ff9fa6e2` (`v0.16.1`), `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3` peeled commit); local `mypy` via locked env | Formatting, linting, type checking, TOML validation, trailing whitespace, EOF, and large-file hygiene. | `git ls-remote` verification of each tag before pinning; local equivalent checks run through the locked `uv 0.11.19` environment, and CI uses setup-uv v9.0.0 with `uv sync --frozen`. |

## 2. 2026-07-26 Athena service pass

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Amazon Athena client | `botocore==1.40.61` service model, Athena API `2017-05-18` | The `AthenaClient` uses exactly the 16 boto operation methods listed below, including batched history hydration and prepared-query detail. It always supplies `WorkGroup`, `QueryExecutionContext` (catalog/database), and a client request token to `start_query_execution`. `AthenaClient.start_query(...)` accepts an optional `output_location` and adds `ResultConfiguration.OutputLocation` only when its caller supplies that value. The shipped `AthenaQueryVM` query runner does not supply `output_location`; it relies on the selected workgroup's enforced customer S3 or Athena managed-results configuration. An enabled eligible request adds `ResultReuseConfiguration.ResultReuseByAgeConfiguration` with the validated age. Default requests omit reuse; managed results and caller output overrides cannot use it. List/result continuations are opaque `NextToken` values. | Source-derived operation inventory is compared exactly with the locked Botocore model, with explicit high-risk input-member checks. Unit tests cover every operation, output and reuse request variants, response mapping, pagination, output-configuration failures, error normalization, and result-header handling. |
| Athena page and result handoff | Internal `AthenaPageVM` / `OpenS3LocationRequest` contract | Query, History, Results, and Saved are connection- and region-scoped. Athena renders Source, Workgroup, Catalog, and Database as four individually framed selectors in an unframed row; its focus order is source, workgroup, catalog, database, tabs, then the active view. Query controls precede the Query editor and Execution detail; Run and Stop use stable `5x3` terminal geometry with positive-height content fully inside the controls frame. The client accepts one read-only parsed statement, can interrupt submission and stop only app-started active executions, and loads results a page at a time with a 10,000-row cumulative VM ceiling. A Glue handoff prefills a database/table-qualified `SELECT *` starter ending in `LIMIT 5`, supplies the exact catalog/database through `QueryExecutionContext`, explicitly projects SQL into the mounted editor, and never auto-executes it. Known result-location, context, and workgroup start rejections retain fixed redacted categories through the runner and VM. A result handoff reloads the selected execution and requires a succeeded execution, matching active connection/region/context, and a valid `s3://` output location before handing the exact identity to S3. Full SQL, raw boto responses, and result values do not enter logs or crash dumps. | `tests/unit/domain/test_athena.py`, `tests/unit/domain/test_sql_policy.py`, Athena VM tests, `tests/integration/test_athena_page.py`, `tests/integration/test_glue_athena_navigation.py`, `tests/integration/test_athena_s3_handoff.py`, demo tests, and Athena snapshots. |
| Athena local result exports | Athena `GetQueryExecution` / `GetQueryResults`; S3 `HeadObject` / `GetObject` | Loaded exports capture the visible projection. Complete CSV/JSON exports page the original execution, independent of the display ceiling. Original AWS CSV reads the authoritative customer-S3 artifact of a successful execution whose Athena `StatementType` is `DML` (Athena reports `SELECT` as `DML`), rejects managed results, and pins `GetObject` with the observed ETag and optional version. Execution metadata consumes `ManagedQueryResultsConfiguration.Enabled`; body reads use sized `StreamingBody.read` and close the response context. Normalized CSV escapes null/backslashes; JSON keeps ordered columns and positional rows. Defaults bound output to 256 MiB, normalized rows to 1,000,000, provider requests to 10,000 and processing to 300 seconds, with chunks at most 64 KiB. Local writes stage privately and require an explicit acknowledged version for replacement. Cancellation drains owned I/O and preserves an already-published success. | Export domain/store/VM tests cover encodings, resource limits, malformed pages, revision and cancellation races. Artifact tests verify exact read requests and denial/expiry handling; actual application tests cover review, replacement, scope, actions and terminal geometry. Live AWS and native Windows verification remain deferred. |

Exact boto operation ledger (16):

```text
list_work_groups
get_work_group
list_data_catalogs
list_databases
list_table_metadata
get_table_metadata
list_query_executions
get_query_execution
batch_get_query_execution
start_query_execution
stop_query_execution
get_query_results
list_named_queries
batch_get_named_query
list_prepared_statements
get_prepared_statement
```

## 3. 2026-07-28 Glue, Athena, and Iceberg integration pass

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| AWS Glue client | `botocore==1.40.61` service model, Glue API `2017-03-31` | `GlueClient` uses exactly the 11 Glue boto operations below. `get_caller_identity` is the sole STS call and supplies the account ID used to construct a crawler ARN before `get_tags`. All pages preserve opaque continuation tokens and map raw SDK responses into immutable domain records. | `tests/unit/domain/test_glue.py`, Glue VM/service/integration tests, and documentation source comparison cover operations, mapping, pagination, tags, errors, and exact record shapes. |
| Shared catalog/query records | Internal `domain.data_catalog` and `domain.query` contracts | `TableRef(catalog_name, database_name, table_name, connection_name, region)` is the complete cross-service table identity. `QueryContext(connection_name, region, workgroup, catalog, database)` is the Athena execution identity. `TableFormat` classifies Iceberg, Hive, Hudi, Delta, and Other from normalized Glue metadata. | Domain tests cover exact format markers, malformed values, quoting, scope equality, and foreign-context rejection. Navigation integration tests exercise exact and missing connection/region cases. |
| Iceberg metadata inspection | Internal `IcebergInspector` over `AthenaQueryRunner`; Apache Iceberg metadata tables exposed by Athena | Snapshots/history/manifests/files/partitions/refs retain at most 100/100/500/1000/500/100 rows. Each SQL request adds one lookahead row to detect truncation. Fixed-schema views use explicit projections and ordering; dynamic partitions use `SELECT *` without ordering. The visible plan must precede each mounted-UI read. Metadata reads preserve the selected connection, region and revalidated workgroup. | Domain, VM and mounted UI tests cover exact planned/executed SQL, shape validation, caps, coverage, visible-plan admission, cancellation and source isolation. |
| Cross-service messages | Internal immutable VM message contract | `OpenAthenaTableRequest(TableRef, snapshot_id?)`, `CopyTableReferenceRequest(TableRef)`, `OpenGlueTableRequest(TableRef)`, and `OpenS3LocationRequest(connection_name, region, uri, preferred_pane, reveal_object)` are exact runtime-validated envelopes. `CopyTableReferenceRequest` stores the canonical identifier and source identity in the authoritative typed in-app clipboard; the OS clipboard write then goes through the single app-level writer, which reports the checkable clipboard port's result and never reports an unacknowledged OSC 52 write as a copy. The composition root serializes table handoffs, rejects missing/changed identities, and restores complete representable Athena query/result state plus Glue catalog, Iceberg view, and snapshot selection when a mutation fails or is superseded. | Message unit tests plus Glue↔Athena and Athena/Glue→S3 integration tests cover runtime validation, typed clipboard delivery, bounded discovery, full-state rollback, cancellation, shutdown, and stale request suppression. |
| Public actions | Internal `ActionRegistry`, `KeymapStore`, and command palette contract | The complete source-derived ledger below includes Glue/Athena view commands, selector commands, execution controls, and cross-service actions. Glue copy requires a selected Catalog table. Athena insert requires a typed clipboard value from the active Athena connection and region; a missing or foreign-source value leaves the editor and clipboard unchanged. Athena remains a single-context service, and generated SQL is a quoted database/table-relative `LIMIT 5` starter without auto-execution. The active service remains selected while focus is inside its content. A fitted one-line Commands legend is centered; enabled visible chips dispatch the same action registry path as shortcuts and palette entries, disabled chips are inert, and clickability does not add Tab stops. Its overflow behavior and shortcut bindings are unchanged. | Keymap fidelity, command-palette, action-routing, Glue/Athena navigation, nav-menu, legend, and E2E tests pin availability, selector routing, source guards, focus selection, fitted legend behavior, click parity, and no-auto-run behavior. |
| Demo providers and journeys | Internal in-memory EMR/Glue/Athena/S3 contracts | `demo-dev`, `demo-prod`, and `demo-shared` expose disjoint EMR applications/runs and Iceberg records plus resolvable log, metadata, data, and result S3 URIs. Returning to a connection reuses that connection's EMR client without sharing mutable state across profiles. In-memory Athena validates exact contexts, request token bounds, canonical S3 output locations, opaque operation/context-bound pagination tokens, collection fingerprints, and UTF-8 before mutation. Result CSV bytes match the displayed `ResultPage`. | Demo provider boundary tests, three-profile content/snapshot guards, navigation tests, and Journey 9 verify Glue → Athena → explicit execution → S3 without network access. |

Exact Glue boto operation ledger (11):

```text
get_databases
get_tables
get_table
get_partitions
get_column_statistics_for_table
get_jobs
get_job_runs
get_crawlers
get_crawler
get_crawler_metrics
get_tags
```

Exact STS boto operation ledger (1):

```text
get_caller_identity
```

Public Glue and Athena action ledger:

```text
athena.cancel
athena.choose_catalog
athena.choose_database
athena.choose_workgroup
athena.complete
athena.copy_cell
athena.copy_row
athena.execute
athena.export_results
athena.filter_results
athena.format_sql
athena.history
athena.insert_snippet
athena.insert_table_ref
athena.inspect_cell
athena.load_more
athena.open_in_glue
athena.open_result_location
athena.open_sql
athena.query
athena.reset_results
athena.results
athena.save_snippet
athena.save_sql
athena.save_sql_as
athena.saved
athena.sort_results
athena.sql_authoring
glue.catalog
glue.choose_crawler_state
glue.choose_run_state
glue.compare_tables
glue.copy_table_ref
glue.crawlers
glue.iceberg_info
glue.jobs
glue.load_more
glue.open_s3_location
glue.query_in_athena
glue.time_travel_in_athena
```

Public cross-service message ledger:

```text
OpenS3LocationRequest
OpenAthenaTableRequest
CopyTableReferenceRequest
OpenGlueTableRequest
```

## 4. 2026-08-02 maintenance pass

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Python runtime dependency ownership | `vmx==3.1.0`, `textual==8.2.8`, `reactivex==4.1.0`, and `rich==15.0.0` from `uv.lock` | Every production import is directly declared: VMx provides lifecycle/composition primitives, Textual owns the TUI runtime, Reactivex owns observable protocols/subjects, and Rich provides markup escaping. `boto3` is no longer declared directly because production creates clients through `aioboto3`; Botocore remains direct for configuration, models, and exceptions. VMx's documented deep module paths remain supported public imports; root-facade imports are preferred for newly touched code, without a mechanical 46-module churn. | Built wheel metadata inspection, import inventory over `src/aws_tui`, exact installed-source inspection, isolated wheel smoke, and full unit/integration/snapshot/E2E coverage. |
| GitHub Actions CI/release/publish workflow | `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` (`v7.0.1`), `astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9` (`v9.0.0`), `actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a` (`v7.0.1`), `actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c` (`v8.0.1`), `pypa/gh-action-pypi-publish@dc37677b2e1c63e2034f94d8a5b11f265b73ba33` (`v1.14.2` peeled commit), `peter-evans/create-pull-request@5f6978faf089d4d20b00c7766989d076bb2fc7f1` (`v8.1.1`), `actions/configure-pages@45bfe0192ca1faeb007ade9deae92b16b8254a0d` (`v6.0.0`), `actions/upload-pages-artifact@fc324d3547104276b827a68afc52ff2a11cc49c9` (`v5.0.0`), and `actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346` (`v5.0.1`) | Current major-version contracts for checkout, uv installation/cache, artifact exchange, trusted PyPI publishing, Homebrew PR creation, and Pages deployment. CI's stable `ci gate` now includes an unconditional documentation-contract job. | GitHub release API plus peeled `git ls-remote` tag verification on 2026-08-02; workflow guard tests, YAML parsing, local docs build, package build, and installed-wheel smoke. |

## 5. 2026-08-25 maintenance pass

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Python runtime and AWS SDK graph | `aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==5.1.0`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.11.5`, `sqlglot==30.17.0`, `anyio==4.14.2`, and `aiofiles==25.1.0` from `uv.lock` | VMx and the other runtime packages use public facades or documented module paths. The Textual compatibility adapter uses exact-version private hooks (`_bindings`, `_pre_process`, and `_handle_exception`) because Textual 8.2.8 has no equivalent public binding-replacement and lifecycle-recovery surface; the exact Textual pin prevents unreviewed drift. VMx owns command admission/cancellation, modal focus restoration, immutable form construction, observable state, component lifecycle, filtering, and paging. AWS operations and request members are validated against the locked Botocore models. | Full unit, integration, snapshot, and E2E tiers; minimum-direct-dependency tests; import/layer checks; VMx compatibility regressions for command cancellation, retired pager generations, form validation, and modal restoration; source-derived Botocore operation and input-member tests. |
| VMx 3.23 compatibility and specialization | `vmx==3.23.0` from `uv.lock`; runtime requirement `vmx>=3.23.0,<4.0.0` | `FocusCoordinatorVM` delegates modal save/restore behavior to public `DiscriminatorVM.modal_open()` / `modal_close()`. `S3ConnectionFormVM` supplies complete field and model validation through `FormVMBuilder` at construction time. Athena drains public `AsyncRelayCommand.is_executing` admission state after cancellation and tracks the provider task behind nested command execution so shutdown waits for cancellation-resistant I/O. No VM reaches into VMx private fields. | Focus, Settings form, Athena query/results, VMx smoke, mypy, and lifecycle tests run against the locked package. The [VMx 3.23 maintenance audit](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/specs/2026-08-25-vmx-3-23-maintenance-audit.md) records adopted and rejected candidates plus production-line metrics. |
| Bounded AWS operational state | Botocore service contracts above plus internal provider-error taxonomy | EMR requests at most 50 applications or job runs per page; application discovery stops above 100 pages or 1,000 records, and bulk job-run discovery stops above 100 pages. User-driven Glue Catalog, Glue Jobs, Glue Crawlers, and EMR job-run collections stop at 1,000 items through a bounded VMx token-pager specialization. Athena history, saved-query, and context collections stop at 1,000 items, while result rows stop at 10,000, through an app-owned bounded snapshot pager that retains VMx commands. A visible, snapshot-stable safety-limit state replaces the ordinary load-more affordance when a ceiling ends pagination. Log discovery classifies only the run-relative suffix so user prefixes cannot impersonate worker markers. Recursive S3 deletion stops above 100 listing pages or 10,000 objects and reports how many objects were already removed. S3 `SlowDown` and `RequestLimitExceeded` responses map to `ThrottledError`; service availability and transport failures map to `ProviderUnreachableError`. | Exact request-shape and pager tests assert page size, page ceilings, collection ceilings, final-page clipping, refresh and snapshot preservation, visible truncation state, partial-delete diagnostics, repeated-token rejection, run-relative log classification, and throttling versus reachability behavior. |
| Bounded local and cross-provider state | Internal `InMemoryFS` and `CrossFs` contracts | Demo objects are limited to 100 MiB each and 256 MiB in aggregate, and a directory listing fails closed above 10,000 entries. Recursive cross-provider copy and move traversals stop above 10,000 entries or 128 levels; owned staging data is cleaned after a limit failure. | In-memory filesystem boundary tests cover known-size and streamed writes, overwrite accounting, and listing ceilings. Cross-filesystem tests cover entry/depth rejection and stage cleanup. |
| Packaging and developer tooling | `hatchling==1.32.0`, `testcontainers==4.15.0`, and `textual-dev==1.8.0` from `uv.lock`; `build-system.requires` constrained to `hatchling>=1.31.0,<2` | CI, release, Pages, and bootstrap sync/export with `--locked`, so a stale lock fails instead of silently installing it. Bootstrap installs all dependency groups. The Textual development CLI used by `scripts/dev.sh` is declared explicitly. Wheel and sdist members must exclude repository metadata, tests, local caches, and traversal paths; both artifacts must contain every source Python module, `py.typed`, and packaged theme stylesheet, while the sdist must also retain its build metadata and PyPI readme. | `uv lock --check`, script/workflow guard tests, real wheel/sdist builds, `scripts.check_dist`, Twine metadata checks, isolated wheel and sdist install smoke, and a Textual CLI invocation. |
| GitHub Actions and pre-commit toolchain | `astral-sh/setup-uv@20cfd1bf945f4377ade1205e4dbc17946fc9a30d` (`v10.0.1`), `ruff-pre-commit@1f1e8bf348ff38fc88619a38d3ca4d9c56abea49` (`v0.16.5`), `pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`), `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`), and the other immutable action refs of that pass (§4); current pins are in [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` | Workflow jobs retain least-privilege permissions and bounded timeouts. CI and release export every locked dependency group before pip-audit. Pages and wiki publication run only from `main`, including manual dispatch, so a branch-controlled checkout cannot receive the wiki deploy key. The wiki deploy key is checked before it is written. The Homebrew checkout does not persist its cross-repository token. Artifact contents are checked before upload or publication. | Official tag/ref verification, YAML guard tests, pre-commit, shellcheck, and local workflow-equivalent package/docs commands. |
| Local S3-compatible harness | Docker image `adobe/s3mock:5.2.0@sha256:7a37f0d796e81a28b970c892dcae532797014616b3312b467af8f0274ebf0c26`; `testcontainers==4.15.0` from `uv.lock` | Independent S3-compatible endpoint, readiness probe, seeded buckets/objects, path-style config, arbitrary test credentials, and host port exposure. | The former MinIO community image was removed because every usable community release is affected by [GHSA-hv4r-mvr4-25vw](https://github.com/advisories/GHSA-hv4r-mvr4-25vw), while the nominally fixed AIStor image requires a commercial license and rejects writes without one. Adobe S3Mock 5.2.0 is license-free, digest-pinned, exposed only on `127.0.0.1`, and passes the same nine strict S3FS/CrossFs protocol tests through the public `testcontainers.core.container.DockerContainer` API. Manual trace also covers `scripts/test-services/s3/docker-compose.yml`, `seed.py`, and `config-snippet.toml`. |

Exact S3 boto operation ledger (16):

```text
AbortMultipartUpload
CompleteMultipartUpload
CopyObject
CreateBucket
CreateMultipartUpload
DeleteObject
DeleteObjects
GetObject
GetObjectTagging
HeadBucket
HeadObject
ListBuckets
ListObjectsV2
PutObject
UploadPart
UploadPartCopy
```

## 6. 2026-09-10 dependency maintenance pass

Pins not listed here are unchanged from the previous pass. Only the four refs below moved. Every other
contract, boundary, and verification method is unchanged and restated here, so
this section is the complete record of that pass. Later
passes supersede its pins; [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` hold the current ones.
`anyio` 4.14.2 → 4.15.1, `platformdirs` 4.11.5 → 4.11.8, `sqlglot` 30.17.0 →
30.18.0, and `ruff-pre-commit` v0.16.5 → v0.16.6. The three locked packages are
transitive-facing utilities consumed through public APIs; `ruff-pre-commit` is
lint tooling whose ref was verified against the upstream tag rather than taken
from the bump alone.

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Python runtime and AWS SDK graph | `aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==5.1.0`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.11.8`, `sqlglot==30.18.0`, `anyio==4.15.1`, and `aiofiles==25.1.0` from `uv.lock` | VMx and the other runtime packages use public facades or documented module paths. The Textual compatibility adapter uses exact-version private hooks (`_bindings`, `_pre_process`, and `_handle_exception`) because Textual 8.2.8 has no equivalent public binding-replacement and lifecycle-recovery surface; the exact Textual pin prevents unreviewed drift. VMx owns command admission/cancellation, modal focus restoration, immutable form construction, observable state, component lifecycle, filtering, and paging. AWS operations and request members are validated against the locked Botocore models. | Full unit, integration, snapshot, and E2E tiers; minimum-direct-dependency tests; import/layer checks; VMx compatibility regressions for command cancellation, retired pager generations, form validation, and modal restoration; source-derived Botocore operation and input-member tests. |
| VMx 3.23 compatibility and specialization | `vmx==3.23.0` from `uv.lock`; runtime requirement `vmx>=3.23.0,<4.0.0` | `FocusCoordinatorVM` delegates modal save/restore behavior to public `DiscriminatorVM.modal_open()` / `modal_close()`. `S3ConnectionFormVM` supplies complete field and model validation through `FormVMBuilder` at construction time. Athena drains public `AsyncRelayCommand.is_executing` admission state after cancellation and tracks the provider task behind nested command execution so shutdown waits for cancellation-resistant I/O. No VM reaches into VMx private fields. | Focus, Settings form, Athena query/results, VMx smoke, mypy, and lifecycle tests run against the locked package. The [VMx 3.23 maintenance audit](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/specs/2026-08-25-vmx-3-23-maintenance-audit.md) records adopted and rejected candidates plus production-line metrics. |
| Bounded AWS operational state | Botocore service contracts above plus internal provider-error taxonomy | EMR requests at most 50 applications or job runs per page; application discovery stops above 100 pages or 1,000 records, and bulk job-run discovery stops above 100 pages. User-driven Glue Catalog, Glue Jobs, Glue Crawlers, and EMR job-run collections stop at 1,000 items through a bounded VMx token-pager specialization. Athena history, saved-query, and context collections stop at 1,000 items, while result rows stop at 10,000, through an app-owned bounded snapshot pager that retains VMx commands. A visible, snapshot-stable safety-limit state replaces the ordinary load-more affordance when a ceiling ends pagination. Log discovery classifies only the run-relative suffix so user prefixes cannot impersonate worker markers. Recursive S3 deletion stops above 100 listing pages or 10,000 objects and reports how many objects were already removed. S3 `SlowDown` and `RequestLimitExceeded` responses map to `ThrottledError`; service availability and transport failures map to `ProviderUnreachableError`. | Exact request-shape and pager tests assert page size, page ceilings, collection ceilings, final-page clipping, refresh and snapshot preservation, visible truncation state, partial-delete diagnostics, repeated-token rejection, run-relative log classification, and throttling versus reachability behavior. |
| Bounded local and cross-provider state | Internal `InMemoryFS` and `CrossFs` contracts | Demo objects are limited to 100 MiB each and 256 MiB in aggregate, and a directory listing fails closed above 10,000 entries. Recursive cross-provider copy and move traversals stop above 10,000 entries or 128 levels; owned staging data is cleaned after a limit failure. | In-memory filesystem boundary tests cover known-size and streamed writes, overwrite accounting, and listing ceilings. Cross-filesystem tests cover entry/depth rejection and stage cleanup. |
| Packaging and developer tooling | `hatchling==1.32.0`, `testcontainers==4.15.0`, and `textual-dev==1.8.0` from `uv.lock`; `build-system.requires` constrained to `hatchling>=1.31.0,<2` | CI, release, Pages, and bootstrap sync/export with `--locked`, so a stale lock fails instead of silently installing it. Bootstrap installs all dependency groups. The Textual development CLI used by `scripts/dev.sh` is declared explicitly. Wheel and sdist members must exclude repository metadata, tests, local caches, and traversal paths; both artifacts must contain every source Python module, `py.typed`, and packaged theme stylesheet, while the sdist must also retain its build metadata and PyPI readme. | `uv lock --check`, script/workflow guard tests, real wheel/sdist builds, `scripts.check_dist`, Twine metadata checks, isolated wheel and sdist install smoke, and a Textual CLI invocation. |
| GitHub Actions and pre-commit toolchain | `astral-sh/setup-uv@20cfd1bf945f4377ade1205e4dbc17946fc9a30d` (`v10.0.1`), `ruff-pre-commit@321478e58f4938179c6b86e4ddfa923d1547a49b` (`v0.16.6`), `pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`), `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`), and the other immutable action refs of that pass (§4); current pins are in [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` | Workflow jobs retain least-privilege permissions and bounded timeouts. CI and release export every locked dependency group before pip-audit. Pages and wiki publication run only from `main`, including manual dispatch, so a branch-controlled checkout cannot receive the wiki deploy key. The wiki deploy key is checked before it is written. The Homebrew checkout does not persist its cross-repository token. Artifact contents are checked before upload or publication. | Official tag/ref verification, YAML guard tests, pre-commit, shellcheck, and local workflow-equivalent package/docs commands. |
| Local S3-compatible harness | Docker image `adobe/s3mock:5.2.0@sha256:7a37f0d796e81a28b970c892dcae532797014616b3312b467af8f0274ebf0c26`; `testcontainers==4.15.0` from `uv.lock` | Independent S3-compatible endpoint, readiness probe, seeded buckets/objects, path-style config, arbitrary test credentials, and host port exposure. | The former MinIO community image was removed because every usable community release is affected by [GHSA-hv4r-mvr4-25vw](https://github.com/advisories/GHSA-hv4r-mvr4-25vw), while the nominally fixed AIStor image requires a commercial license and rejects writes without one. Adobe S3Mock 5.2.0 is license-free, digest-pinned, exposed only on `127.0.0.1`, and passes the same nine strict S3FS/CrossFs protocol tests through the public `testcontainers.core.container.DockerContainer` API. Manual trace also covers `scripts/test-services/s3/docker-compose.yml`, `seed.py`, and `config-snippet.toml`. |

Exact S3 boto operation ledger (16):

```text
AbortMultipartUpload
CompleteMultipartUpload
CopyObject
CreateBucket
CreateMultipartUpload
DeleteObject
DeleteObjects
GetObject
GetObjectTagging
HeadBucket
HeadObject
ListBuckets
ListObjectsV2
PutObject
UploadPart
UploadPartCopy
```

## 7. 2026-09-17 dependency maintenance pass

Pins not listed here are unchanged from the previous pass. Only the three refs below moved. Every other
contract, boundary, and verification method is unchanged and restated here, so
this section is the complete record of that pass. Later
passes supersede its pins; [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` hold the current ones.
`astral-sh/setup-uv` v10.0.1 → v10.1.0, `ruff-pre-commit` v0.16.6 → v0.16.8,
and the S3Mock harness image 5.2.0 → 5.2.2. The action and hook refs were
verified against the upstream tags with `git ls-remote` rather than taken from
the bumps alone, and the S3Mock digest was verified against the Docker Hub
manifest for the `5.2.2` tag. The hook ref was taken one patch past the
dependabot proposal so it matches the locked `ruff==0.16.8` the lint tier runs.
The same pass moved the unledgered development-only `cairosvg`, `fonttools`,
and `ruff` lock entries. A grouped update was additionally rejected because its grouped
`pytest-textual-snapshot` 1.1.0 bump forces pytest 8 and syrupy 4, a downgrade.

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Python runtime and AWS SDK graph | `aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==5.1.0`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.11.8`, `sqlglot==30.18.0`, `anyio==4.15.1`, and `aiofiles==25.1.0` from `uv.lock` | Public runtime facades and locked Botocore models define the consumed APIs. See [runtime and Textual compatibility contracts](#81-runtime-and-textual-compatibility-contracts) for ownership, private hooks, recovery and pin requirements. | Recorded checks are grouped in [verification scope and regressions](#811-verification-scope-and-regressions). This dated entry is not a new full-suite or native-platform execution claim. |
| VMx 3.23 compatibility and specialization | `vmx==3.23.0` from `uv.lock`; runtime requirement `vmx>=3.23.0,<4.0.0` | `FocusCoordinatorVM` delegates modal save/restore behavior to public `DiscriminatorVM.modal_open()` / `modal_close()`. `S3ConnectionFormVM` supplies complete field and model validation through `FormVMBuilder` at construction time. Athena drains public `AsyncRelayCommand.is_executing` admission state after cancellation and tracks the provider task behind nested command execution so shutdown waits for cancellation-resistant I/O. No VM reaches into VMx private fields. | Focus, Settings form, Athena query/results, VMx smoke, mypy, and lifecycle tests run against the locked package. The [VMx 3.23 maintenance audit](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/specs/2026-08-25-vmx-3-23-maintenance-audit.md) records adopted and rejected candidates plus production-line metrics. |
| Bounded AWS operational state | Botocore service contracts above plus internal provider-error taxonomy | EMR requests at most 50 applications or job runs per page; application discovery stops above 100 pages or 1,000 records, and bulk job-run discovery stops above 100 pages. User-driven Glue Catalog, Glue Jobs, Glue Crawlers, and EMR job-run collections stop at 1,000 items through a bounded VMx token-pager specialization. Athena history, saved-query, and context collections stop at 1,000 items, while result rows stop at 10,000, through an app-owned bounded snapshot pager that retains VMx commands. A visible, snapshot-stable safety-limit state replaces the ordinary load-more affordance when a ceiling ends pagination. Log discovery classifies only the run-relative suffix so user prefixes cannot impersonate worker markers. Recursive S3 deletion stops above 100 listing pages or 10,000 objects and reports how many objects were already removed. S3 `SlowDown` and `RequestLimitExceeded` responses map to `ThrottledError`; service availability and transport failures map to `ProviderUnreachableError`. | Exact request-shape and pager tests assert page size, page ceilings, collection ceilings, final-page clipping, refresh and snapshot preservation, visible truncation state, partial-delete diagnostics, repeated-token rejection, run-relative log classification, and throttling versus reachability behavior. |
| Bounded local and cross-provider state | Internal `InMemoryFS` and `CrossFs` contracts | Demo objects are limited to 100 MiB each and 256 MiB in aggregate, and a directory listing fails closed above 10,000 entries. Recursive cross-provider copy and move traversals stop above 10,000 entries or 128 levels; owned staging data is cleaned after a limit failure. | In-memory filesystem boundary tests cover known-size and streamed writes, overwrite accounting, and listing ceilings. Cross-filesystem tests cover entry/depth rejection and stage cleanup. |
| Packaging and developer tooling | `hatchling==1.32.0`, `testcontainers==4.15.0`, and `textual-dev==1.8.0` from `uv.lock`; `build-system.requires` constrained to `hatchling>=1.31.0,<2` | CI, release, Pages, and bootstrap sync/export with `--locked`, so a stale lock fails instead of silently installing it. Bootstrap installs all dependency groups. The Textual development CLI used by `scripts/dev.sh` is declared explicitly. Wheel and sdist members must exclude repository metadata, tests, local caches, and traversal paths; both artifacts must contain every source Python module, `py.typed`, and packaged theme stylesheet, while the sdist must also retain its build metadata and PyPI readme. | `uv lock --check`, script/workflow guard tests, real wheel/sdist builds, `scripts.check_dist`, Twine metadata checks, isolated wheel and sdist install smoke, and a Textual CLI invocation. |
| GitHub Actions and pre-commit toolchain | `astral-sh/setup-uv@bec219d24cd3e171d82865faccec33120bb574f4` (`v10.1.0`), `ruff-pre-commit@2eeb5678de71a00c0902cbda7105d328432f72cb` (`v0.16.8`), `pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`), `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`), and the other immutable action refs of that pass (§4); current pins are in [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` | Workflow jobs retain least-privilege permissions and bounded timeouts. CI and release export every locked dependency group before pip-audit. Pages and wiki publication run only from `main`, including manual dispatch, so a branch-controlled checkout cannot receive the wiki deploy key. The wiki deploy key is checked before it is written. The Homebrew checkout does not persist its cross-repository token. Artifact contents are checked before upload or publication. | Official tag/ref verification, YAML guard tests, pre-commit, shellcheck, and local workflow-equivalent package/docs commands. |
| Local S3-compatible harness | Docker image `adobe/s3mock:5.2.2@sha256:e7c36014dcf4c7f0f6bec9de888477d1d9b8f55eceb7d9c1186f70d7aadf81ca`; `testcontainers==4.15.0` from `uv.lock` | Independent S3-compatible endpoint, readiness probe, seeded buckets/objects, path-style config, arbitrary test credentials, and host port exposure. | The former MinIO community image was removed because every usable community release is affected by [GHSA-hv4r-mvr4-25vw](https://github.com/advisories/GHSA-hv4r-mvr4-25vw), while the nominally fixed AIStor image requires a commercial license and rejects writes without one. Adobe S3Mock 5.2.2 is license-free, digest-pinned, exposed only on `127.0.0.1`, and passes the same nine strict S3FS/CrossFs protocol tests through the public `testcontainers.core.container.DockerContainer` API. Manual trace also covers `scripts/test-services/s3/docker-compose.yml`, `seed.py`, and `config-snippet.toml`. |
| Local DuckDB Iceberg preview | `duckdb==1.5.5` from `uv.lock`, optional extra `duckdb` | Extensions `httpfs`, `aws`, `iceberg` loaded per connection. `iceberg_scan(path)` with the named parameter `snapshot_from_id`. `CREATE OR REPLACE SECRET (TYPE s3, PROVIDER credential_chain, PROFILE, REGION)`. The setting `unsafe_enable_version_guessing`. `DuckDBPyConnection.interrupt()` for cancellation. Errors consumed as `duckdb.HTTPException` with `.status_code`, and `duckdb.InterruptException`. Eager credential validation is a 1.4+ refinement, not a floor guarantee: at 1.3 `CREATE OR REPLACE SECRET` accepts a nonexistent profile, so a bad profile degrades to a later, less precise outcome instead of `AUTH_REQUIRED`. | Port unit tests drive an injected fake connection; no test spawns a real engine. A floor test under `tests/minimum_runtime/` exercises the real package when the extra is installed. |

Exact S3 boto operation ledger (16):

```text
AbortMultipartUpload
CompleteMultipartUpload
CopyObject
CreateBucket
CreateMultipartUpload
DeleteObject
DeleteObjects
GetObject
GetObjectTagging
HeadBucket
HeadObject
ListBuckets
ListObjectsV2
PutObject
UploadPart
UploadPartCopy
```

## 8. 2026-09-26 dependency maintenance pass

Pins not listed here are unchanged from the previous pass. Only the two refs below moved. Every other
contract, boundary, and verification method is unchanged and restated here, so
this section is the complete record of that pass. Later
passes supersede its pins; [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` hold the current ones.
`platformdirs` 4.11.8 → 4.11.10 and `hatchling` 1.32.0 → 1.32.3. Both are patch
bumps of packages consumed through public APIs: `platformdirs` resolves
config/cache paths behind `src/aws_tui/infra/paths.py`, and `hatchling` is the
PEP 517 backend, exercised by the real wheel and sdist builds rather than taken
from the bump alone. Each was pinned to exactly the version its dependabot PR
proposed: `uv lock --upgrade-package` offers `platformdirs` 4.12.0 and
`hatchling` 1.32.4, and the former is a minor bump of the package that resolves
this app's config and cache directories, so it belongs in its own reviewed
change rather than folded in here.


This section also records one *new* integration point rather than a moved pin: the local DuckDB Iceberg preview, added with the `duckdb` optional extra. Its row is carried in the table below.

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Python runtime and AWS SDK graph | `aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==5.1.0`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.11.10`, `sqlglot==30.18.0`, `anyio==4.15.1`, and `aiofiles==25.1.0` from `uv.lock` | Public runtime facades and locked Botocore models define the consumed APIs. See [runtime and Textual compatibility contracts](#81-runtime-and-textual-compatibility-contracts) for ownership, private hooks, recovery and pin requirements. | Recorded checks are grouped in [verification scope and regressions](#811-verification-scope-and-regressions). This dated entry is not a new full-suite or native-platform execution claim. |
| VMx 3.23 compatibility and specialization | `vmx==3.23.0` from `uv.lock`; runtime requirement `vmx>=3.23.0,<4.0.0` | `FocusCoordinatorVM` delegates modal save/restore behavior to public `DiscriminatorVM.modal_open()` / `modal_close()`. `S3ConnectionFormVM` supplies complete field and model validation through `FormVMBuilder` at construction time. Athena drains public `AsyncRelayCommand.is_executing` admission state after cancellation and tracks the provider task behind nested command execution so shutdown waits for cancellation-resistant I/O. No VM reaches into VMx private fields. | Focus, Settings form, Athena query/results, VMx smoke, mypy, and lifecycle tests run against the locked package. The [VMx 3.23 maintenance audit](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/specs/2026-08-25-vmx-3-23-maintenance-audit.md) records adopted and rejected candidates plus production-line metrics. |
| Bounded AWS operational state | Botocore service contracts above plus internal provider-error taxonomy | EMR requests at most 50 applications or job runs per page; application discovery stops above 100 pages or 1,000 records, and bulk job-run discovery stops above 100 pages. User-driven Glue Catalog, Glue Jobs, Glue Crawlers, and EMR job-run collections stop at 1,000 items through a bounded VMx token-pager specialization. Athena history, saved-query, and context collections stop at 1,000 items, while result rows stop at 10,000, through an app-owned bounded snapshot pager that retains VMx commands. A visible, snapshot-stable safety-limit state replaces the ordinary load-more affordance when a ceiling ends pagination. Log discovery classifies only the run-relative suffix so user prefixes cannot impersonate worker markers. Recursive S3 deletion stops above 100 listing pages or 10,000 objects and reports how many objects were already removed. S3 `SlowDown` and `RequestLimitExceeded` responses map to `ThrottledError`; service availability and transport failures map to `ProviderUnreachableError`. | Exact request-shape and pager tests assert page size, page ceilings, collection ceilings, final-page clipping, refresh and snapshot preservation, visible truncation state, partial-delete diagnostics, repeated-token rejection, run-relative log classification, and throttling versus reachability behavior. |
| Bounded local and cross-provider state | Internal `InMemoryFS` and `CrossFs` contracts | Demo objects are limited to 100 MiB each and 256 MiB in aggregate, and a directory listing fails closed above 10,000 entries. Recursive cross-provider copy and move traversals stop above 10,000 entries or 128 levels; owned staging data is cleaned after a limit failure. | In-memory filesystem boundary tests cover known-size and streamed writes, overwrite accounting, and listing ceilings. Cross-filesystem tests cover entry/depth rejection and stage cleanup. |
| Packaging and developer tooling | `hatchling==1.32.3`, `testcontainers==4.15.0`, and `textual-dev==1.8.0` from `uv.lock`; `build-system.requires` constrained to `hatchling>=1.31.0,<2` | CI, release, Pages, and bootstrap sync/export with `--locked`, so a stale lock fails instead of silently installing it. Bootstrap installs all dependency groups. The Textual development CLI used by `scripts/dev.sh` is declared explicitly. Wheel and sdist members must exclude repository metadata, tests, local caches, and traversal paths; both artifacts must contain every source Python module, `py.typed`, and packaged theme stylesheet, while the sdist must also retain its build metadata and PyPI readme. | `uv lock --check`, script/workflow guard tests, real wheel/sdist builds, `scripts.check_dist`, Twine metadata checks, isolated wheel and sdist install smoke, and a Textual CLI invocation. |
| GitHub Actions and pre-commit toolchain | `astral-sh/setup-uv@bec219d24cd3e171d82865faccec33120bb574f4` (`v10.1.0`), `ruff-pre-commit@2eeb5678de71a00c0902cbda7105d328432f72cb` (`v0.16.8`), `pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`), `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`), and the other immutable action refs of that pass (§4); current pins are in [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml` | Workflow jobs retain least-privilege permissions and bounded timeouts. CI and release export every locked dependency group before pip-audit. Pages and wiki publication run only from `main`, including manual dispatch, so a branch-controlled checkout cannot receive the wiki deploy key. The wiki deploy key is checked before it is written. The Homebrew checkout does not persist its cross-repository token. Artifact contents are checked before upload or publication. | Official tag/ref verification, YAML guard tests, pre-commit, shellcheck, and local workflow-equivalent package/docs commands. |
| Local S3-compatible harness | Docker image `adobe/s3mock:5.2.2@sha256:e7c36014dcf4c7f0f6bec9de888477d1d9b8f55eceb7d9c1186f70d7aadf81ca`; `testcontainers==4.15.0` from `uv.lock` | Independent S3-compatible endpoint, readiness probe, seeded buckets/objects, path-style config, arbitrary test credentials, and host port exposure. | The former MinIO community image was removed because every usable community release is affected by [GHSA-hv4r-mvr4-25vw](https://github.com/advisories/GHSA-hv4r-mvr4-25vw), while the nominally fixed AIStor image requires a commercial license and rejects writes without one. Adobe S3Mock 5.2.2 is license-free, digest-pinned, exposed only on `127.0.0.1`, and passes the same nine strict S3FS/CrossFs protocol tests through the public `testcontainers.core.container.DockerContainer` API. Manual trace also covers `scripts/test-services/s3/docker-compose.yml`, `seed.py`, and `config-snippet.toml`. |
| Local DuckDB Iceberg preview | `duckdb==1.5.5` from `uv.lock`, optional extra `duckdb` | Extensions `httpfs`, `aws`, `iceberg` loaded per connection. `iceberg_scan(path)` with the named parameter `snapshot_from_id`. `CREATE OR REPLACE SECRET (TYPE s3, PROVIDER credential_chain, PROFILE, REGION)`. The setting `unsafe_enable_version_guessing`. `DuckDBPyConnection.interrupt()` for cancellation. Errors consumed as `duckdb.HTTPException` with `.status_code`, and `duckdb.InterruptException`. Eager credential validation is a 1.4+ refinement, not a floor guarantee: at 1.3 `CREATE OR REPLACE SECRET` accepts a nonexistent profile, so a bad profile degrades to a later, less precise outcome instead of `AUTH_REQUIRED`. | Port unit tests drive an injected fake connection; no test spawns a real engine. A floor test under `tests/minimum_runtime/` exercises the real package when the extra is installed. |

Exact S3 boto operation ledger (16):

```text
AbortMultipartUpload
CompleteMultipartUpload
CopyObject
CreateBucket
CreateMultipartUpload
DeleteObject
DeleteObjects
GetObject
GetObjectTagging
HeadBucket
HeadObject
ListBuckets
ListObjectsV2
PutObject
UploadPart
UploadPartCopy
```

### 8.1. Runtime and Textual compatibility contracts

**Runtime ownership and pins**

VMx and the other runtime packages use public facades or documented module paths.
VMx owns command admission/cancellation, modal focus restoration, immutable form
construction, observable state, component lifecycle, filtering, and paging.
AWS operations and request members are validated against the locked Botocore models.

The exact Textual pin prevents unreviewed drift. It is a runtime requirement in
`pyproject.toml`, not merely a development constraint.
`uv pip install --resolution lowest-direct .` resolves `textual==8.2.8`, so the
shipped floor and tested version are the same.

**Private compatibility hooks**

The Textual compatibility adapter uses `_bindings`, `_pre_process`,
`_handle_exception`, `Screen._clear_tooltip`, and `_xterm_parser.XTermParser`.
Textual 8.2.8 has no equivalent public binding-replacement, lifecycle-recovery,
tooltip-dismissal, or input-parser surface.

The app also overrides `_fatal_error` and the public `App.panic`, which
`_handle_exception` calls for an unhandled error. After the terminal is restored,
Textual 8.2.8 prints that error as a traceback with frame locals, or as the
error's own rendering, and it does not redact either. The overrides put a redacted
traceback without frame locals in `_exit_renderables` instead. Like Textual,
`_fatal_error` then calls `_close_messages_no_wait`.

Two widgets also override private Textual methods. The base screen overrides
`Screen._update_auto_focus` so that no widget takes the focus for one refresh
after a dialog closes. The S3 object details table overrides `DataTable._on_idle`
and repaints after Textual measures its columns: Textual 8.2.8 keeps rows drawn
before the measurement cached at the header widths.

Textual calls `Screen._clear_tooltip` from `Screen._on_screen_suspend`.
The app calls that same routine on `AppBlur`, which Textual 8.2.8 leaves uncovered.

Theme validation reads the `DEFAULT_CSS` of every loaded widget class through
`DOMNode._css_bases` and `DOMNode._get_default_css`, in `_widget_default_css`
and `_parse_with_widget_default_css` in `src/aws_tui/app.py`. It calls
`_get_default_css` on a stand-in that carries only `_node_bases`, because
Textual 8.2.8's `_get_default_css` reads only `self._node_bases`. Textual 8.2.8
has no public surface that lists a widget class's default CSS before it mounts.

The bracketed-paste guard in `src/aws_tui/ui/paste_guard.py` takes its default
clock from `textual._time.get_time`, the clock that Textual's parser uses for
its escape timeouts. It also imports the `BRACKETED_PASTE_START` and
`BRACKETED_PASTE_END` constants from `textual._xterm_parser` to find the paste
markers. Textual 8.2.8 has no public name for either marker.

**Mouse capture and animation cleanup**

The same `AppBlur` handler releases held mouse capture through public
`App.capture_mouse(None)`. `App._watch_app_focus` drops focus without releasing capture.

`ScrollBar._on_mouse_capture` calls `App._realtime_animation_begin`, which calls
`gc.disable()` under `PAUSE_GC_ON_SCROLL`.
Textual pairs that animation start only with `MouseRelease`.

**Bracketed-paste recovery**

`XTermParser` is subclassed for the bracketed-paste guard.
`XTermParser.parse` leaves `bracketed_paste` set forever when the closing
`\x1b[201~` is split by more than `constants.ESCAPE_DELAY`.

The `ParseTimeout` path abandons the partial sequence without returning its bytes
to `paste_buffer`. The app then keeps repainting while every key is swallowed.

`App.get_driver_class` wraps the selected driver instead of forking an input loop.
The wrapper rebinds the module-level `XTermParser` name that each Textual driver
uses to build its parser.

Those construction sites are `linux_driver.py:426`, `linux_inline_driver.py:129`,
`web_driver.py:187`, and `win32.py:230`.
Only `feed`, `tick`, and `parse_mouse_code` are overridden. Bracketed paste stays enabled.

**Resize negotiation and environment precedence**

Unless the user exported `TEXTUAL_SMOOTH_SCROLL`, `main()` rebinds
`textual.constants.SMOOTH_SCROLL` to `False` before `App.run`.
An explicit `TEXTUAL_SMOOTH_SCROLL` wins in either direction.

`constants` reads the environment once at import time.
Setting the variable after `aws_tui.app` has imported Textual does nothing.
`_xterm_parser.py:319-323` resolves the name through the module at parse time.

In Textual 8.2.8, that flag has exactly one use site: accepting the
`mode_id == "2048"` in-band window-resize report.
Clearing it restores the `SIGWINCH` fallback, which
`drivers/linux_driver.py:246-248` makes a no-op after in-band resize negotiation.

**Resize tradeoffs**

`App.supports_smooth_scrolling` is assigned only from the resulting
`InBandWindowResize` message at `app.py:5016-5019`. It is read only at `scrollbar.py:395`.
A scrollbar drag therefore animates towards the pointer instead of tracking it.

`LinuxDriver._enable_mouse_pixels` is reachable only from that same branch.
It writes `\x1b[?1016h`; see `linux_driver.py:474-482` and `:145-150`.
Without that branch, mouse coordinates stay cell-granular.

Both losses are Textual's own behaviour on iTerm2 and Terminal.app, which never
negotiate 2048. They also apply on Windows, whose driver has no in-band resize path.

**Stale resize modes and mouse coordinates**

The in-band resize report handler at `_xterm_parser.py:271-283` sets `mouse_pixels`
unconditionally. Neither `SMOOTH_SCROLL` nor `IS_ITERM` gates it.

Mode 2048 left set by an earlier app would otherwise switch the parser to pixel
coordinates without mode 1016 negotiation.
This divides every SGR click by the pixel/cell ratio.
`CellMouseXTermParser.parse_mouse_code` keeps the two halves in step.


**Detached service widgets**

Textual 8.2.8 keeps generation-keyed query results in ancestor `_query_one_cache` instances.
Old entries retain removed pages and their VMs until eviction.
After content removal, the app discards entries whose cached node is detached.
It preserves cache capacities and attached entries.

This adapter uses `DOMNode._query_one_cache` with `LRUCache.keys`, `get` and `discard`.
Content lifecycle tests verify collection after replacement and host reset.


#### 8.1.1. Verification scope and regressions

The dated rows retain the dependency versions recorded for their respective passes.
Later maintenance sections record subsequent pin changes.
This inventory identifies the checks for these contracts; it does not claim that they all ran in the current pass.
A local stub, source check or Pilot result does not establish native-platform or live AWS coverage.

- **App blur:** `tests/integration/test_app_blur_cleanup.py` checks tooltip and mouse-capture cleanup,
  including the balanced realtime-animation count.
- **Paste recovery:** `tests/unit/ui/test_paste_guard.py` reproduces the stock parser wedge and checks its module-level parser binding.
  `tests/integration/test_paste_guard_recovery.py` feeds split-marker bytes into a running app and verifies a subsequent key response.
- **Terminal protocols:** `tests/unit/ui/test_terminal_protocol.py` covers stock resize negotiation and stale-mode pixel-coordinate collapse.
  It checks the `SIGWINCH` gate, the single `SMOOTH_SCROLL` use site and its indirect scrollbar and mouse-pixel consumers.
  It also verifies that the default is settled before `App.run`.
- **VMx:** Compatibility regressions cover command cancellation, retired pager generations, form validation and modal restoration.
- **SDK and broader tiers:** Source-derived Botocore tests check consumed operations and input members.
  Full unit, integration, snapshot, E2E, minimum-direct-dependency and import/layer checks provide the broader verification inventory.


## 9. Known model gaps

| Consumed contract | Pinned version | What the model does not offer | Consequence |
|---|---:|---|---|
| `glue:GetJobRuns` state filter | `botocore==1.40.61` service model, Glue API `2017-03-31` | `GetJobRunsRequest` models exactly `JobName`, `MaxResults`, `NextToken`. There is no `States` member, so the server-side run-state filter `GlueClient.list_job_runs_page` probes for is permanently unavailable. | Run-state filtering applies locally to one 200-run page. An empty filtered page can have matching runs on later pages. Press `l` (`glue.load_more`), choose **Load more Glue rows** in the palette, or click the runs footer marked "· more available". Each action fetches the next page. `tests/docs/test_contract_parity.py::test_glue_get_job_runs_still_has_no_modeled_states_filter` fails the moment AWS adds the member, at which point the probe goes live and this row can be removed. |
| `emr-serverless:StartJobRun` idempotency | `botocore==1.40.61` service model, EMR Serverless API `2021-07-13` | `clientToken` is a required, `idempotencyToken: true` member; the SDK auto-fills a fresh UUID per call, not per user intent. | `JobRunCloneVM` creates one token per form intent and reuses it after submission errors. A field edit or successful submission rotates the token. If AWS accepts a request but its response is lost, retrying in the unchanged open form returns the existing run. Cancelling and reopening the form creates a new intent and token. `tests/unit/vm/emr_serverless/test_clone_vm.py` covers reuse and rotation; `tests/unit/domain/test_emr_serverless.py` asserts the wire field. The Athena path supplies `ClientRequestToken` the same way. |

## 10. Deferred contract checks

- External upstream documentation was not exhaustively re-queried for every
  library API. The concrete code paths above were checked against the locked
  dependency graph and strengthened with tests where this pass changed behavior.

## 11. EMR clone request fidelity

The verification used installed `botocore==1.40.61` and EMR Serverless API `2021-07-13` on 2026-09-30.
It included service-model inspection, exact request tests and live modal rendering tests.
`GetJobRun` retains the full driver discriminator and optional
`configurationOverrides` (application and monitoring configuration),
`executionTimeoutMinutes`, `retryPolicy`, `mode`, `executionIamPolicy` and `tags`.

The explicit `StartJobRun` builder forwards only modeled request fields and deep-copies nested values.
It preserves supplied strings and distinguishes omitted arguments from empty arguments, empty containers and zero.
Only Spark drivers and BATCH/STREAMING modes are accepted.
Unknown or unsupported nested settings fail closed.
Newer AWS API fields absent from this installed model are not silently discarded.

Source application release/network/image/worker values are review context only.
The clone inherits current application settings and discloses unknown equality and hidden defaults.
Response identifiers, state and resource usage are never resubmitted.
The review shows source identity and old/new values before Submit.

JSON editors escape Unicode separators.
Arguments accept `null` for omission.
Spark parameters use a JSON string or `null` to preserve mixed line endings.
Every request-affecting edit rotates the intent token.
Equal reapplication and unchanged ambiguous retries retain it.
Submission errors suppress raw SDK text and exception chains so diagnostics cannot echo request values.

Evidence: `tests/unit/domain/test_emr_serverless.py`,
`tests/unit/vm/emr_serverless/test_clone_vm.py`,
`tests/unit/ui/emr_serverless/test_clone_modal.py`,
`tests/integration/test_emr_page.py` and
`tests/snapshot/test_emr_clone_modal.py`. These use stubs and demo data; they do
not establish permissions or successful execution in a live AWS account.

## 12. 2026-10-03 EMR selected-run cancellation

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| EMR selected-run cancellation | `botocore==1.40.61`, EMR Serverless API `2021-07-13` | `CancelJobRun` consumes exactly `applicationId` and `jobRunId`; the optional shutdown grace field is omitted. The acknowledgement is discarded and supplies no lifecycle state. Its dedicated config uses `total_max_attempts=1`, standard mode, 10-second connect and 60-second read timeouts. Shared read/submission retries stay unchanged. IAM permission is `emr-serverless:CancelJobRun`. | Locked-model request contracts, synthetic single-attempt transport and cleanup/error tests, VM identity/reservation tests, and real Pilot confirmation, source/selection replacement, polled rendering, safe feedback, key/palette/hint tests. |
| Cancellation UI and demo ownership | Internal PageVM / VMx lifecycle and Textual confirmation contract | `emr.cancel` defaults to printable `x`; keyboard, conditional service palette and hint invoke one action. PageVM reserves through confirmation/request, captures source/application/run, and revalidates before dispatch and feedback. Acknowledgement leaves cached state untouched; existing reads expose CANCELLING/CANCELLED. Demo cancellation stops the selected clone state walk. | Controlled provider-boundary reads and recorded captured calls; rapid keys, in-flight repeats, modal input/remapping, owner teardown, category guidance and no stale notification Pilot tests. |

## 13. 2026-10-03 S3 current-object properties

| Integration point | Pinned version / ref | Consumed contract | Verification method |
|---|---:|---|---|
| Object details reads | `botocore==1.40.61`, S3 API `2006-03-01` | `HeadObject` consumes `Bucket`, `Key` and optional `ChecksumMode=ENABLED`; ordinary HEAD is retried after denied/unsupported optional checksum access. `GetObjectTagging` consumes `Bucket`, `Key` and the reported `VersionId` when present, including literal `null`. Required IAM is `s3:GetObject`, `s3:GetObjectTagging` and, for version tagging, `s3:GetObjectVersionTagging`. Optional KMS checksum access may require `kms:Decrypt` / `kms:GenerateDataKey`. | Locked SDK input models, recorded read-only request traces, partial-denial/redaction tests and actual app/Pilot rendering. |
| Inspector UI/lifetime | Internal PaneVM and Textual modal contracts | `pane.object_details`, unique default `ctrl+o`, label **S3 object details**; actual navigation/input focus refuses cached pane selections. Current cursor focus resolves the coordinator's active rendered S3 pane and selected row. Palette/Commands defer and revalidate their exact origin. Selection generations discard late results; source/page replacement closes; close/unmount cancels and drains reads and removes subscriptions. | Physical nav focus, separate bucket/prefix/parent/local/empty refusals, captured cursor/rendered-row restoration, held-read/source/page and modal containment Pilot tests. |
| Literal read-only values | `ObjectDetailField(label, value, copy_value)` | Full-value wrapping viewer, Copy / Ctrl+C; missing fields and denied partial sections are unavailable, returned empty strings/maps remain copyable. User data is literal Rich Text / read-only TextArea. ETag/checksums remain separate; checksum verification is not performed. No content verification, content download, editing, version browsing or listing hot-path HEAD/tagging reads. | Complete/minimal HEAD fixtures, long Unicode/markup/JSON copy tests, truthful clipboard failures, normal/narrow ready/partial snapshots and six actual-app rendered states. |

## 14. 2026-10-06 EMR CloudWatch log reader

Verified against installed `botocore==1.40.61`, CloudWatch Logs API `2014-03-28`.
The connection-owned logs facade uses `DescribeLogStreams` with `logGroupName`,
`logStreamNamePrefix`, `orderBy=LogStreamName`, `limit=50` and optional `nextToken`.
`FilterLogEvents` receives `logGroupName`, exactly one discovered name in
`logStreamNames`, inclusive `startTime`/`endTime`, `limit=1000` and optional
`nextToken`. The fixed interval is reused across every page. No server filter,
unmask option, account-wide search, or newer `startFromHead` field is consumed.

Missing `nextToken` ends pagination; empty pages with a token continue, and a
repeated/cyclic token raises a safe provider error. Discovery fails above
100 pages or 200 streams, counting rejected/duplicate returned records.

Reads fail above 100 pages, 10,000 events (including duplicates), 8 MiB of UTF-8 message
bytes or 1 MiB per event. Each operation has a 30 seconds deadline, including
client cleanup.

Stream names allow 512 Unicode characters / 2048 UTF-8 bytes;
ids and tokens have separate bounded storage. Configuration must explicitly
report CloudWatch enabled. A literal custom prefix is discovered conservatively;
only names unambiguously identifying the selected application/run are accepted.

Reader permissions are `logs:DescribeLogStreams` and `logs:FilterLogEvents` on
the configured group; these are separate from the job runtime role's logging
write permissions. See the [EMR logging guide](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/logging.html)
and [FilterLogEvents API](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_FilterLogEvents.html).
The provider classifies failures through the existing AWS error mapper, then
exposes fresh fixed-message exceptions with no original exception chain or log
bodies. S3's reader remains unchanged.

Exact CloudWatch Logs operation ledger:

```text
DescribeLogStreams
FilterLogEvents
```

Evidence: `tests/unit/domain/test_emr_cloudwatch_logs.py`, metadata tests in
`tests/unit/domain/test_emr_serverless.py`, facade tests, network-free demo
parity tests and `tests/docs/test_contract_parity.py`. These are local stubs and
in-memory reads, not evidence of permissions or live AWS execution.

## 15. 2026-10-08 dependency maintenance pass

Pins not listed here are unchanged from the previous pass. SQLGlot 30.21.0, Hatchling 1.32.4, Markdown 3.11, and fontTools 4.66.0 are accepted. The other accepted updates are mypy 2.4.0, Ruff 0.16.10, setup-uv v10.2.0, and S3Mock 5.2.3. The Ruff hook matches the locked Ruff version. Both the Compose services
and the integration fixture use the same immutable S3Mock image.

The grouped #337 proposal is accepted only for Ruff and mypy. Its
pytest-textual-snapshot 1.1.0 update pins Syrupy 4.8.0, which requires
pytest below 9. The resulting pytest 8.4.2 downgrade is rejected because
[PYSEC-2026-1845](https://github.com/pypa/advisory-database/blob/main/vulns/pytest/PYSEC-2026-1845.yaml)
fixes vulnerable temporary-directory handling in 9.0.3. Development
requirements now require `pytest>=9.0.3`; the lock retains pytest 9.1.1,
pytest-textual-snapshot 1.0.0, and Syrupy 6.0.0.

The rejected stack also
looks for `.svg` snapshots instead of the committed `.raw` snapshots. A standalone Athena comparison rendered the same normalized SVG, so
this is a storage-format incompatibility rather than a UI regression.

Verification runs locally on macOS, including SQL-policy and Iceberg contracts, application and snapshot tests, and Docker S3-compatible tests. It also includes pre-commit, documentation generation and a strict build, and wheel/sdist validation. GitHub Actions remain manual-only and are not dispatched. These checks do not establish Linux or Windows verification or publish the
generated documentation.

## 16. 2026-10-17 dependency maintenance pass

This pass accepts the nine Dependabot updates in PRs #381–#389.
PyArrow moves to `26.0.0`; its declared range is now `>=25.0.1,<27`.
The minimum remains `25.0.1`.
The Parquet preview uses `ParquetFile`, metadata, batch iteration, types and codecs.
Those interfaces remain available. PyArrow 26 requires Python 3.11 or later,
which matches this project's Python floor.

The other runtime updates are SQLGlot `30.22.0`, platformdirs `4.12.4` and
regex `2026.9.29`. Local checks exercise read-only SQL validation, Iceberg types,
native regex deadlines, Parquet previews and path selection. Ruff `0.17.0`
uses the existing explicit Python 3.11 target and matches its pinned hook.

Verification runs locally on macOS. Hosted Actions remain manual-only and
are not dispatched. These checks do not establish native Windows/Linux or
minimum-dependency runtime coverage. They do not publish the website.

The following sections record the pins at this pass, consumed contracts and
available regression checks. They do not claim that every listed check ran in this pass.
[Section 20](#20-2026-11-09-dependency-maintenance-pass) records the current pins.
Dated earlier passes retain their historical pins and evidence.

**Python runtime and AWS SDK graph**

`aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==5.1.0`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.12.4`, `sqlglot==30.22.0`, `pyarrow==26.0.0`, `anyio==4.15.1`, and `aiofiles==25.1.0` from `uv.lock`

VMx and the other runtime packages use public facades or documented module paths.
Textual remains pinned to `8.2.8` because the application isolates several private
compatibility hooks.

The unchanged [Textual contracts in section 8.1](#81-runtime-and-textual-compatibility-contracts)
cover dynamic bindings, lifecycle error recovery, tooltip and mouse cleanup,
bracketed-paste parsing, and in-band resize behavior. Local regression tests
verify those adapters against the installed source. Runtime floors retain the
same exact Textual pin.

Log filtering uses `regex==2026.9.29`, the locked release, as a runtime
dependency. Native search deadlines contain expensive patterns. Patterns must pass validation in both engines. VERSION0 matching follows
the timeout engine, including its Unicode case folding and brace syntax. The EMR guide records the filter limits and recovery controls.

Existing tests cover unit, integration, snapshot, E2E and minimum-direct-dependency
contracts. This pass runs affected tests against the locked dependencies.
Import and layer checks verify the boundaries.

`tests/integration/test_app_blur_cleanup.py` verifies tooltip teardown, mouse
capture release, and balanced realtime animation after `AppBlur`.
`tests/unit/ui/test_paste_guard.py` reproduces the stock parser's wedge and
checks the module-level parser replacement. `tests/integration/test_paste_guard_recovery.py`
verifies that a live app answers keys after split-marker recovery.

`tests/unit/ui/test_terminal_protocol.py` checks stock 2048 negotiation and
pixel-coordinate behavior against installed Textual source. It verifies the
`SIGWINCH` gate, `SMOOTH_SCROLL` consumers, and the default before `App.run`.

VMx regressions verify command cancellation, retired pager generations, form
validation, and modal restoration. Botocore tests derive operations and input
members from the installed service models.

**VMx 3.23 compatibility and specialization**

`vmx==3.23.0` from `uv.lock`; runtime requirement `vmx>=3.23.0,<4.0.0`

`FocusCoordinatorVM` delegates modal save/restore behavior to public `DiscriminatorVM.modal_open()` / `modal_close()`. `S3ConnectionFormVM` supplies complete field and model validation through `FormVMBuilder` at construction time. Athena drains public `AsyncRelayCommand.is_executing` admission state after cancellation and tracks the provider task behind nested command execution so shutdown waits for cancellation-resistant I/O. No VM reaches into VMx private fields.

Existing checks: Focus, Settings form, Athena query/results, VMx smoke, mypy and lifecycle tests exercise the locked package. The [VMx 3.23 maintenance audit](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/specs/2026-08-25-vmx-3-23-maintenance-audit.md) records adopted and rejected candidates plus production-line metrics.

**Bounded AWS operational state**

Botocore service contracts above plus internal provider-error taxonomy

EMR requests at most 50 applications or job runs per page. Application discovery stops above 100 pages or 1,000 records. Bulk job-run discovery stops above 100 pages. User-driven Glue Catalog, Glue Jobs, Glue Crawlers, and EMR job-run collections stop at 1,000 items through a bounded VMx token-pager specialization.

Athena history, saved-query, and context collections stop at 1,000 items, while result rows stop at 10,000. Both limits apply through an app-owned bounded snapshot pager that retains VMx commands. A visible, snapshot-stable safety-limit state replaces the ordinary load-more affordance when a ceiling ends pagination. Log discovery classifies only the run-relative suffix so user prefixes cannot impersonate worker markers.

Recursive S3 deletion stops above 100 listing pages or 10,000 objects and reports how many objects were already removed. S3 `SlowDown` and `RequestLimitExceeded` responses map to `ThrottledError`; service availability and transport failures map to `ProviderUnreachableError`.

Existing checks: Exact request-shape and pager tests assert page size, page ceilings, collection ceilings, final-page clipping, refresh and snapshot preservation, and visible truncation state. They also assert partial-delete diagnostics, repeated-token rejection, run-relative log classification, and throttling versus reachability behavior.

**Bounded local and cross-provider state**

Internal `InMemoryFS` and `CrossFs` contracts

Demo objects are limited to 100 MiB each and 256 MiB in aggregate, and a directory listing fails closed above 10,000 entries. Recursive cross-provider copy and move traversals stop above 10,000 entries or 128 levels; owned staging data is cleaned after a limit failure.

Existing checks: In-memory filesystem boundary tests cover known-size and streamed writes, overwrite accounting and listing ceilings. Cross-filesystem tests cover entry/depth rejection and stage cleanup.

**Packaging and developer tooling**

`hatchling==1.32.4`, `testcontainers==4.15.0`, and `textual-dev==1.8.0` from `uv.lock`; `build-system.requires` constrained to `hatchling>=1.31.0,<2`

CI, release, Pages, and bootstrap sync/export with `--locked`, so a stale lock fails instead of silently installing it. Bootstrap installs all dependency groups. The Textual development CLI used by `scripts/dev.sh` is declared explicitly.

Wheel and sdist members must exclude repository metadata, tests, local caches, and traversal paths. Both artifacts must contain every source Python module, `py.typed`, and packaged theme stylesheet. The sdist must also retain its build metadata and PyPI readme.

Available checks: `uv lock --check`, script/workflow guards, wheel/sdist builds,
`scripts.check_dist`, Twine checks, isolated installation and Textual CLI invocation.
This pass validates the lock, guards, builds, artifact contents and Twine metadata.

**GitHub Actions and pre-commit toolchain**

`astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884` (`v10.3.0`), `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9` (`v7.0.2`), `actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333` (`v8.0.2`), `ruff-pre-commit@44b5042edab9382aba712eed4f9c7bab7a3d6a3e` (`v0.17.0`), `pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`), `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`), and the other immutable action refs of that pass (§4); current pins are in [§20](#20-2026-11-09-dependency-maintenance-pass) and `.github/workflows/*.yml`

The locked formatter is `ruff==0.17.0`. Official upstream tags and PyPI
artifact hashes are checked before integration. The setup-uv update adds an
optional architecture input; these workflows keep their existing inputs and
`uv==0.13.4`. Checkout commands require uv >= 0.13.4; locked development
tooling requires pip >= 26.2.2. These floors include the emSign CA bundle fix.

Workflow jobs retain least-privilege permissions and bounded timeouts. CI and release export every locked dependency group before pip-audit. Pages and wiki publication run only from `main`, including manual dispatch, so a branch-controlled checkout cannot receive the wiki deploy key. The wiki deploy key is checked before it is written. The Homebrew checkout does not persist its cross-repository token.

Artifact contents are checked before upload or publication.

This pass verifies official tags and artifact hashes, YAML guards, pre-commit,
shellcheck, package builds and documentation locally.

**Local S3-compatible harness**

Docker image `adobe/s3mock:5.2.3@sha256:ab01a6946750f451ca215a47e91030695b260e4003b8a5a6201d25029b8fca92`; `testcontainers==4.15.0` from `uv.lock`

Independent S3-compatible endpoint, readiness probe, seeded buckets/objects, path-style config, arbitrary test credentials, and host port exposure.

Prior validation: The former MinIO community image was removed because every usable community release is affected by [GHSA-hv4r-mvr4-25vw](https://github.com/advisories/GHSA-hv4r-mvr4-25vw). The nominally fixed AIStor image requires a commercial license and rejects writes without one. Adobe S3Mock 5.2.3 is license-free, digest-pinned and exposed only on `127.0.0.1`. It passed nine strict S3FS/CrossFs protocol tests through the public `testcontainers.core.container.DockerContainer` API. This pass changes neither that harness nor the S3 provider and does not rerun Docker tests.

**Local DuckDB Iceberg preview**

`duckdb==1.5.5` from `uv.lock`, optional extra `duckdb`

Extensions `httpfs`, `aws`, `iceberg` loaded per connection. `iceberg_scan(path)` with the named parameter `snapshot_from_id`. `CREATE OR REPLACE SECRET (TYPE s3, PROVIDER credential_chain, PROFILE, REGION)`. The setting `unsafe_enable_version_guessing`. `DuckDBPyConnection.interrupt()` for cancellation.

Errors consumed as `duckdb.HTTPException` with `.status_code`, and `duckdb.InterruptException`. Eager credential validation is a 1.4+ refinement, not a floor guarantee. At 1.3, `CREATE OR REPLACE SECRET` accepts a nonexistent profile. Thus, a bad profile degrades to a later, less precise outcome instead of `AUTH_REQUIRED`.

Existing checks: Port unit tests use injected fake connections. The optional floor test under `tests/minimum_runtime/` uses a real engine for extension loading, settings, credential-secret preparation, and `SELECT 1`. It does not scan a real Iceberg table.

Exact S3 boto operation ledger (18):

```text
AbortMultipartUpload
CompleteMultipartUpload
CopyObject
CreateBucket
CreateMultipartUpload
DeleteObject
DeleteObjects
GetBucketVersioning
GetObject
GetObjectTagging
HeadBucket
HeadObject
ListBuckets
ListObjectsV2
ListObjectVersions
PutObject
UploadPart
UploadPartCopy
```


**Exact historical S3 versions**

`botocore==1.40.61`, S3 API `2006-03-01`; Textual `8.2.8`

`ListObjectVersions` uses both key and version markers, filters exact keys and
rejects repeated or missing continuation markers.
Every selected-version HEAD, fallback HEAD, tagging and GET carries its exact
`VersionId`, including literal `null`.
Reads refuse changed observations and never fall back to current content.
Delete markers have no file content; directory buckets are unsupported.

Recovery binds supported content headers, user metadata and tags to one new key.
Conditional PUT or multipart completion refuses replacement.
Recovery never calls DeleteObject; cancellation drains unfinished upload cleanup
and preserves published or uncertain destinations.
The version-bearing transfer label cannot become a generic current-content retry.

The palette action `pane.object_versions` has no default key.
Captured pane ownership and browser generations guard read publication and
confirmation. Accepted transfers use the shared runtime independently of modal lifetime.

Checks include recorded SDK requests, error and cancellation boundaries,
an isolated versioned Moto HTTP endpoint, and actual application keyboard flows.
Moto 5.2.3 rejects explicit-version HEAD in never-versioned and suspended buckets;
those HTTP combinations remain unverified. Unit request tests and enabled-bucket
retained-null HTTP tests do not establish live AWS parity.

**Reviewed recursive S3 folder uploads**

`botocore==1.40.61`, S3 API `2006-03-01`; Textual `8.2.8`

The separate `pane.upload_folder` workflow plans at most 10,000 entries and 128 levels, with no payload reads or mutations during review.
Four workers publish objects independently. Empty directories and unsupported local entries produce no marker objects.
Default publication uses `IfNoneMatch=*`; explicit replacement binds the reviewed ETag through `IfMatch`.
These conditions apply to `PutObject` and `CompleteMultipartUpload`; unsupported endpoints fail without an unconditional fallback.

Each attempt records publication certainty separately from cancellation and cleanup.
Cancellation aborts only owned unfinished multipart uploads and never deletes published objects.
Retry rechecks failed/unattempted objects, preserves prior destinations, and excludes successful or uncertain publications.
Fresh pane and generation fences guard every unaccepted review; accepted work retains its captured providers independently of the modal.
The diagnostic journal does not supply durable per-object History or Recovery records.

Checks cover installed SDK request models, isolated Moto HTTP publication/cancellation, controlled races, and mounted application keyboard flows.
These checks do not establish live AWS parity or native Windows/Linux behavior.

**Reviewed one-way local-to-S3 sync**

`botocore==1.40.61`, S3 API `2006-03-01`; Textual `8.2.8`

`pane.sync_folder` applies literal relative-path filters before destination inspection.
Default equality requires checked full-object SHA-256 for equal-sized files.
S3 GET binds the reviewed ETag and available version; current-key reinspection follows complete reads and owned closure.
The optional size/time comparison is explicitly heuristic, never verified content equality.
Dry runs make no mutation requests and can incur GET, download, and KMS access costs.

Immutable selected plans reuse the upload writer's conditional create/update requests and publication receipts.
Synchronous native-control revisions and both confirmation boundaries guard admission.
Fresh retries inspect only eligible previously selected paths, without discovering new files or pruning destination objects.
An unchanged comparison can resolve remaining work while preserving a historical failed receipt.
Published, uncertain, omitted, and started-canceled operations are excluded from automatic retry.

Checks include controlled provider failures, installed SDK requests, isolated HTTP fixtures, and mounted application keyboard flows.
Moto 5.2.3 ignores `IfMatch` on multipart completion.
Unpatched HTTP controls cover creation, empty-object updates, and unchanged second runs.
Separate test-server controls validate the serialized completion condition and its matching/mismatching outcomes.
Those controls do not establish native Moto support or live AWS parity.
Native Windows/Linux and live AWS remain unverified.

## 17. EMR dashboard links

`botocore==1.40.61`, EMR Serverless API `2021-07-13`

`GetDashboardForJobRun` consumes `applicationId`, `jobRunId`, optional `attempt`,
and explicit `accessSystemProfileLogs`. Both identifiers are required lowercase
alphanumeric strings of 1–64 characters.

An attempt is a positive integer;
booleans are rejected. Omission selects the latest attempt. System profile logs
require an explicit opt-in; the request sends `false` by default.
The request uses the reviewed connection's session, region and existing EMR SDK config.

The response supplies `url`, a string of 1–2048 characters. The
[AWS API contract](https://docs.aws.amazon.com/emr-serverless/latest/APIReference/API_GetDashboardForJobRun.html)
sets its validity to one hour after generation. Each accepted Open or Copy
requests a new link. IAM requires `emr-serverless:GetDashboardForJobRun`.

Admission requires HTTPS and a DNS subdomain of `amazonaws.com` or
`amazonaws.com.cn`, with no credentials or port other than 443.
Whitespace, control characters, backslashes and malformed percent escapes are
refused. Valid paths, queries and fragments remain unchanged. Provider errors
use fixed categories; private URL values do not enter diagnostics or saved state.

`emr.dashboard.open` (`U`) and `emr.dashboard.copy` (`Alt+U`) open a review for
the selected Spark/Hive run. Captured source, region, application, run and
selection revision guard delivery. Cancellation or changed ownership prevents
pending handoff. Already admitted browser or clipboard work drains for its
original target; an OS request cannot be recalled.

A successful browser return means dispatch was requested, not that a page loaded.
Browser failure requests clipboard fallback only while the reviewed target remains current.
Clipboard delivery requests defer to the existing native/terminal outcome feedback.
Demo returns fresh synthetic URLs and disables native browser dispatch.

Exact EMR Serverless boto operation ledger (6):

```text
ListApplications
ListJobRuns
GetJobRun
GetDashboardForJobRun
StartJobRun
CancelJobRun
```

Contract tests compare this inventory with source calls and the installed SDK model.
Provider tests check exact request fields, captured region, input/URL validation,
error privacy and synthetic demo behavior. These controlled checks do not
establish live AWS permissions, browser page load or native-platform delivery.

## 18. Release publisher trust contract

The manual release workflow pins `pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086` (`v1.14.3`, peeled commit).
Both TestPyPI and PyPI publishing use this ref. Version 1.14.3 fixes
[GHSA-5xjx-3w67-w9x9](https://github.com/advisories/GHSA-5xjx-3w67-w9x9),
which affects the publisher's Sigstore trust chain in versions through 1.14.2.

This pin changes the publishing dependency. It does not enable automatic
release triggers or authorize a release. Publication remains subject to the
owner's workflow and approval requirements in [Releasing](RELEASING.md).

## 19. 2026-11-08 dependency maintenance pass

This entry records the pins at this pass. [Section 20](#20-2026-11-09-dependency-maintenance-pass)
records the current pins. Earlier dated passes retain their historical pins and evidence.
The declared dependency ranges are unchanged, including the DuckDB `<2` cap.

| Consumer | Locked versions at this pass |
| --- | --- |
| Runtime and AWS SDK | `aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==5.1.0`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.14.5`, `sqlglot==30.24.0`, `pyarrow==26.0.0`, `anyio==4.15.1`, `aiofiles==25.1.0`, `regex==2026.9.29` |
| Optional local preview | `duckdb==1.5.5` |
| Developer tooling | `pytest==9.2.0`, `pytest-asyncio==1.4.1`, `ruff==0.17.3`, `mypy==2.4.1`, `pre-commit==4.7.0`, `hatchling==1.32.4`, `testcontainers==4.15.0`, `textual-dev==1.8.0` |
| Documentation glyph rendering | `fonttools==4.67.0` |

`build-system.requires` constrained to `hatchling>=1.31.0,<2` remains unchanged.
The local harness retains `adobe/s3mock:5.2.3@sha256:ab01a6946750f451ca215a47e91030695b260e4003b8a5a6201d25029b8fca92`.

SQLGlot supplies Athena parsing, read-only statement admission, AST traversal and Iceberg type interpretation.
Its parser precedence changes require the SQL-policy, authoring and Iceberg regression suites.
Platformdirs supplies public config/cache path helpers; its update includes root, XDG and home-resolution fixes.
FontTools supplies `TTFont`, glyph pens and transforms for the documentation hero's vendored Fira Code fonts.

The developer tools retain the existing test plugins, asynchronous fixtures, Python 3.11 lint target and configured type checks.
The [existing consumed contracts](#16-2026-10-17-dependency-maintenance-pass) describe the unchanged runtime and build interfaces.

The immutable tool refs are `astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2` (`v10.3.3`),
`ruff-pre-commit@25bcf95026b96e2dd3c0aec3090c3d6ef6ca2e6c` (`v0.17.3`),
`pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`),
and `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`).
Setup-uv changes manifest lookup and cache reporting; workflows retain explicit `uv==0.13.4`.
The [publisher trust contract](#18-release-publisher-trust-contract) remains current.

Local contract checks cover path selection, SQL admission and authoring, Iceberg interpretation, glyph rendering, workflow guards and ledger parity.
These macOS checks do not establish native Windows/Linux behavior, live AWS compatibility or hosted Actions execution.

## 20. 2026-11-09 dependency maintenance pass


This entry records current pins, updated through 2026-12-23. Earlier dated passes retain their historical pins and evidence.
The declared dependency ranges are unchanged, including the DuckDB `<2` cap, except two changes of 2026-12-21 and
one of 2026-12-23: the sqlglot floor is 30.23.0, the exact regex pin is 2026.12.19, and reactivex may be 6.x (`<7`).

| Consumer | Current locked versions |
| --- | --- |
| Runtime and AWS SDK | `aioboto3==15.5.0`, `aiobotocore==2.25.1`, `botocore==1.40.61`, `textual==8.2.8`, `vmx==3.23.0`, `reactivex==6.1.2`, `rich==15.0.0`, `keyring==25.7.0`, `tomli-w==1.2.0`, `platformdirs==4.16.0`, `sqlglot==30.41.0`, `pyarrow==26.0.1`, `anyio==4.16.0`, `aiofiles==25.1.0`, `regex==2026.12.19` |
| Optional local preview | `duckdb==1.5.5` |
| Developer tooling | `pip==26.3.1`, `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `ruff==0.17.8`, `mypy==2.5.0`, `pre-commit==4.7.0`, `hatchling==1.33.0`, `testcontainers==4.15.0`, `textual-dev==1.8.0` |
| Documentation glyph rendering | `fonttools==4.68.0` |

`build-system.requires` constrained to `hatchling>=1.31.0,<2` remains unchanged.
The local harness retains `adobe/s3mock:5.2.3@sha256:ab01a6946750f451ca215a47e91030695b260e4003b8a5a6201d25029b8fca92`.

On 2026-12-17, platformdirs moved to 4.14.8, regex to 2026.11.25, ruff and its pre-commit hook to 0.17.7 and
setup-uv to v10.4.2. filelock moved to 4.3.0 and markdown to 3.11.4; this table does not list them. Each update is a
patch or calendar release used through public APIs. regex stays an exact pin, because log filters run user patterns.

From 2026-12-19, fontTools also supplies the glyph outlines for diagram text in the committed PNGs. CairoSVG ignores
the fonts embedded in an SVG, so text that it draws uses a font of the computer that runs it.

sqlglot moved to 30.35.0 on 2026-12-16 and to 30.41.0 on 2026-12-20. From 30.32 on, its tokenizer joins a keyword of
several words across a comment, so `GROUP {# x #} BY` is one token and the text inside it is no longer a gap between
tokens. The read-only Athena check reads that text itself and refuses what an engine would not skip.

From 30.37 on, the Presto and Trino tokenizers, and so Athena's, read the words after `SHOW` as tokens instead of one
string. The check gives 30 `SHOW` forms the same result on 30.35.0 and 30.41.0. From 30.39 on, the parser raises a
`ParseError` from its own `RecursionError`. The check and the Iceberg partition reader follow that cause, so a deeply
nested query or type is still refused as nested too deeply.

The declared range still admits all of these behaviors. On 2026-12-20 the fuzz comparison found no accepted write,
second statement or unread `{#` with 30.13.0 and with each of 30.35.0 to 30.41.0. The check from before 2026-12-15,
used as the control, accepted writes with 30.35.0 and 30.41.0.

On 2026-12-21 the sqlglot floor moved from 30.13.0 to 30.23.0. Before 30.23.0 the check refuses four harmless comment
forms, so the minimum-version tests failed. With each of 30.23.0 to 30.34.0, the SQL, Iceberg and Athena domain tests
pass and the fuzz comparison of 250,000 texts found no accepted write or second statement. Before another sqlglot
update, compare its tokenizer and repeat the fuzz comparison with an older check as control.

The declared range is `sqlglot>=30.23.0,<30.42`, capped at the newest fuzzed release, 30.41.0, because installs without the lock (`uv tool install`, `pipx install`, `pip install` from Git) would otherwise resolve an unfuzzed release. Raise the cap only in the change that records the fuzz comparison of the newer release; `tests/docs/test_contract_parity.py::test_sqlglot_range_is_capped_at_the_newest_fuzzed_release` requires this paragraph to name the declared range.

The fuzz comparison is `scripts/sqlglot_fuzz.py`. It runs the control and the candidate sqlglot in separate interpreters over generated texts, compares the Athena tokenizer and parse result of each text, prints every difference, and exits 1 when there is one. It installs nothing, so first install both releases into scratch directories outside the repository, then run it from the checkout:

```text
uv pip install --python .venv/bin/python --target <scratch>/control "sqlglot==<older release>"
uv pip install --python .venv/bin/python --target <scratch>/candidate "sqlglot==<new release>"
.venv/bin/python -P scripts/sqlglot_fuzz.py --control <scratch>/control --candidate <scratch>/candidate --count 250000
```

A difference is a case to explain before the bump. The script runs neither the read-only check nor an engine, so a difference is not a proven bypass, and agreement does not replace the policy-level fuzz comparison that this section records.

On 2026-12-21, platformdirs moved to 4.16.0, pyarrow to 26.0.1 and regex to 2026.12.19; ruff and its pre-commit hook
to 0.17.8, mypy to 2.5.0 and pip to 26.3.1. The regex releases fix hangs and crashes in the matcher. With 2026.11.25,
a log filter with full case folding, such as `(?f).+ss` against `ß`, timed out; a test now covers it. mypy 2.5.0
found that the log formatter treated a record's `exc_info=False` as a traceback; that is fixed.

On 2026-12-23, reactivex moved to 6.1.2, docutils to 0.23.1 (it closes two open security alerts), mkdocs-material
to 9.8.3, pyyaml to 6.0.5, and the Pages upload and Homebrew PR actions to the refs below. The only breaking change in
reactivex 6.0 is that it no longer supports Python 3.10, which aws-tui already requires. VMx 3.23.0 declares
`reactivex>=4.0.4` with no upper bound, so the declared range now admits 6.x (`>=4,<7`). The full local suite passes
with 6.1.2.

AnyIO supplies filesystem operations, thread ownership and cancellation, and Athena polling sleeps.
The existing descriptor claims/drains and preview engine-owner shielding remain required:
canceling an awaiter does not prove its native worker stopped. Production Athena polling
uses positive backoff delays. Pytest retains asyncio auto mode and function-scoped fixture loops.
Ruff retains its Python 3.11 target and current rule set. Pip supplies local artifact installation
and its bundled trust store; external `certifi==2026.10.19` remains unchanged.
Hatchling supplies the locked build backend, dynamic version and package contents.

The immutable tool refs are `astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951` (`v10.4.2`),
`ruff-pre-commit@580f4ecf88124e8226fb96231fe92f115d14b339` (`v0.17.8`),
`pre-commit-hooks@3e8a8703264a2f4a69428a0aa4dcb512790b2c8c` (`v6.0.0`),
and `taplo-pre-commit@ade0f95ddcf661c697d4670d2cfcbe95d0048a0a` (`v0.9.3`).
The Homebrew PR action is `peter-evans/create-pull-request@197560e40247a4a511e4a792e6dbcfbcabd37b03` (`v8.1.4`).
The Pages upload action is `actions/upload-pages-artifact@184611a949513b20f61dfa428290541c8711cfdf` (`v5.0.1`).
Both refs match their release tags (`git ls-remote`, 2026-12-23).

The other current workflow action refs are unchanged since earlier passes:
`actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` (`v7.0.1`),
`actions/configure-pages@45bfe0192ca1faeb007ade9deae92b16b8254a0d` (`v6.0.0`),
`actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346` (`v5.0.1`),
`actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9` (`v7.0.2`),
`actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333` (`v8.0.2`) and
`pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086` (`v1.14.3`, [§18](#18-release-publisher-trust-contract)).
The workflow files (`.github/workflows/*.yml`) are the authority for current pins.

The reviewed upstream release refs and complete PyPI artifact records inform these pins;
they do not establish independent cryptographic signature verification.
Workflows retain explicit `uv==0.13.4` and the
[publisher trust contract](#18-release-publisher-trust-contract).

Candidate acceptance covers lock-object preservation, lint/type/config checks,
async ownership and cancellation consumers, workflow/build guards, documentation parity,
pip's bundled CA labels, locked builds and separate local wheel/sdist pip installs.
Local YAML checks do not establish hosted Actions execution. macOS checks do not
establish Windows/Linux behavior or live AWS compatibility.

DuckDB 2 remains a separate migration: minimum OS/glibc decisions, supported-platform
native cancellation/connection cleanup, signed extension availability and complete
isolated Iceberg/S3 setup and error-classification gates remain required.
