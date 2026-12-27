from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import botocore.session
from botocore import xform_name

ROOT = Path(__file__).parents[2]

_MODELED_OPERATIONS = {
    "athena": {
        "ListWorkGroups",
        "GetWorkGroup",
        "ListDataCatalogs",
        "ListDatabases",
        "ListTableMetadata",
        "GetTableMetadata",
        "ListQueryExecutions",
        "GetQueryExecution",
        "BatchGetQueryExecution",
        "StartQueryExecution",
        "StopQueryExecution",
        "GetQueryResults",
        "ListNamedQueries",
        "BatchGetNamedQuery",
        "ListPreparedStatements",
        "GetPreparedStatement",
    },
    "emr-serverless": {
        "ListApplications",
        "ListJobRuns",
        "GetJobRun",
        "GetDashboardForJobRun",
        "StartJobRun",
        "CancelJobRun",
    },
    "glue": {
        "GetDatabases",
        "GetTables",
        "GetTable",
        "GetPartitions",
        "GetColumnStatisticsForTable",
        "GetJobs",
        "GetJobRuns",
        "GetCrawlers",
        "GetCrawler",
        "GetCrawlerMetrics",
        "GetTags",
    },
    "s3": {
        "CreateBucket",
        "HeadBucket",
        "ListBuckets",
        "ListObjectsV2",
        "ListObjectVersions",
        "GetBucketVersioning",
        "HeadObject",
        "GetObject",
        "GetObjectTagging",
        "PutObject",
        "CopyObject",
        "DeleteObject",
        "DeleteObjects",
        "CreateMultipartUpload",
        "UploadPart",
        "UploadPartCopy",
        "CompleteMultipartUpload",
        "AbortMultipartUpload",
    },
    "sts": {"GetCallerIdentity"},
    "logs": {"DescribeLogStreams", "FilterLogEvents"},
}

_OPERATION_SOURCES = {
    "athena": ("src/aws_tui/domain/athena.py", "src/aws_tui/domain/athena_runner.py"),
    "emr-serverless": ("src/aws_tui/domain/emr_serverless.py",),
    "glue": ("src/aws_tui/domain/glue.py",),
    "s3": (
        "src/aws_tui/domain/s3_fs.py",
        "scripts/test-services/s3/seed.py",
        "src/aws_tui/domain/athena.py",
    ),
    "sts": ("src/aws_tui/infra/aws_session.py", "src/aws_tui/domain/glue.py"),
    "logs": ("src/aws_tui/domain/emr_cloudwatch_logs.py",),
}

_CONSUMED_INPUT_MEMBERS = {
    ("athena", "GetTableMetadata"): {
        "CatalogName",
        "DatabaseName",
        "TableName",
        "WorkGroup",
    },
    ("logs", "DescribeLogStreams"): {
        "logGroupName",
        "logStreamNamePrefix",
        "orderBy",
        "limit",
        "nextToken",
    },
    ("logs", "FilterLogEvents"): {
        "logGroupName",
        "logStreamNames",
        "startTime",
        "endTime",
        "limit",
        "nextToken",
    },
    ("athena", "StartQueryExecution"): {
        "QueryString",
        "ClientRequestToken",
        "QueryExecutionContext",
        "WorkGroup",
        "ResultConfiguration",
        "ResultReuseConfiguration",
    },
    ("emr-serverless", "ListApplications"): {"maxResults", "nextToken"},
    ("emr-serverless", "ListJobRuns"): {
        "applicationId",
        "maxResults",
        "nextToken",
        "states",
    },
    ("emr-serverless", "GetJobRun"): {"applicationId", "jobRunId"},
    ("emr-serverless", "GetDashboardForJobRun"): {
        "applicationId",
        "jobRunId",
        "attempt",
        "accessSystemProfileLogs",
    },
    ("emr-serverless", "CancelJobRun"): {"applicationId", "jobRunId"},
    ("glue", "GetTables"): {"CatalogId", "DatabaseName", "NextToken"},
    ("glue", "GetCrawlerMetrics"): {"CrawlerNameList"},
    ("s3", "ListObjectsV2"): {"Bucket", "Prefix", "Delimiter", "ContinuationToken"},
    ("s3", "DeleteObjects"): {"Bucket", "Delete"},
    ("s3", "GetObjectTagging"): {"Bucket", "Key", "VersionId"},
    ("s3", "HeadObject"): {"Bucket", "Key", "ChecksumMode", "VersionId", "IfMatch"},
    ("s3", "GetObject"): {"Bucket", "Key", "VersionId", "IfMatch"},
    ("s3", "GetBucketVersioning"): {"Bucket"},
    ("s3", "ListObjectVersions"): {"Bucket", "Prefix", "KeyMarker", "VersionIdMarker"},
    ("s3", "UploadPartCopy"): {
        "Bucket",
        "Key",
        "UploadId",
        "PartNumber",
        "CopySource",
        "CopySourceRange",
        "CopySourceIfMatch",
    },
}


def _text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _s3mock_image_from(text: str) -> str:
    """Return the single ``adobe/s3mock`` tag+digest pin named in ``text``."""
    pins = set(re.findall(r"adobe/s3mock:[0-9][^\s\"'`]*@sha256:[0-9a-f]{64}", text))
    assert len(pins) == 1, f"expected exactly one S3Mock pin, found {sorted(pins)}"
    return pins.pop()


def _numbered_section(text: str, title: str) -> str:
    """Return the body of the ``## N. <title>`` section, ignoring its number.

    Matching on the title rather than the rendered number keeps these contract
    assertions stable when sections are inserted, reordered, or renumbered.
    """
    match = re.search(rf"^## [\d.]+\. {re.escape(title)}\s*$", text, flags=re.MULTILINE)
    assert match, f"missing section: {title}"
    return text[match.end() :].partition("\n## ")[0]


def _module(path: str) -> ast.Module:
    return ast.parse(_text(path), filename=path)


def _source_aws_operations(service_name: str) -> set[str]:
    model = botocore.session.get_session().get_service_model(service_name)
    by_method = {xform_name(operation): operation for operation in model.operation_names}
    called_methods: set[str] = set()
    for path in _OPERATION_SOURCES[service_name]:
        for node in ast.walk(_module(path)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                called_methods.add(node.func.attr)
    return {by_method[method] for method in called_methods & set(by_method)}


def _default_binding_actions() -> tuple[str, ...]:
    for node in ast.walk(_module("src/aws_tui/infra/keymap_store.py")):
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "DEFAULT_BINDINGS"
            and isinstance(node.value, ast.Dict)
        ):
            return tuple(
                key.value
                for key in node.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            )
    raise AssertionError("KeymapStore.DEFAULT_BINDINGS not found")


def _registered_service_actions(tmp_path: Path) -> tuple[str, ...]:
    from aws_tui.app import AwsTuiApp
    from aws_tui.composition import build_app_context

    context = build_app_context(
        config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True
    )
    try:
        # Construction registers literal and generated IDs without invoking actions.
        app = AwsTuiApp(context)
        return tuple(
            sorted(
                action
                for action in app._actions.known_actions()
                if action.startswith(("glue.", "athena."))
            )
        )
    finally:
        context.close_unstarted()


def _public_requests() -> tuple[str, ...]:
    return tuple(
        node.name
        for node in _module("src/aws_tui/vm/messages.py").body
        if isinstance(node, ast.ClassDef) and node.name.endswith("Request")
    )


def _text_ledger_block(text: str, heading: str) -> tuple[str, ...]:
    assert heading in text, f"missing ledger heading: {heading}"
    tail = text.split(heading, maxsplit=1)[1]
    assert "```text" in tail, f"missing text ledger after: {heading}"
    block = tail.split("```text", maxsplit=1)[1].split("```", maxsplit=1)[0]
    return tuple(line.strip() for line in block.splitlines() if line.strip())


def _action_id_table_actions(text: str) -> tuple[str, ...]:
    """Extract action IDs from the first table under the Action IDs heading."""
    section = _numbered_section(text, "Action IDs")
    table_lines = [line for line in section.splitlines() if line.startswith("|")]
    assert len(table_lines) >= 3, "missing Action IDs table"

    actions: list[str] = []
    for row in table_lines[2:]:
        first_cell = row.split("|", maxsplit=2)[1]
        actions.extend(re.findall(r"`([^`]+)`", first_cell))
    return tuple(actions)


def test_keybinding_action_table_covers_every_default_action() -> None:
    documented_actions = _action_id_table_actions(_text("docs/keybindings.md"))
    duplicate_or_missing = {
        action: documented_actions.count(action)
        for action in _default_binding_actions()
        if documented_actions.count(action) != 1
    }
    assert duplicate_or_missing == {}


def test_theme_docs_explain_composed_full_custom_themes() -> None:
    for path in ("docs/cookbook.md", "docs/theming.md"):
        text = re.sub(r"\s+", " ", _text(path))
        assert "operational-panes.tcss" in text
        assert "full replacement bypasses the built-in composition" in text
        assert "raw built-in theme, then the shared operational layer" in text


def test_theme_docs_describe_registered_palette_commands() -> None:
    for path in ("docs/cookbook.md", "docs/theming.md"):
        text = _text(path)
        assert "Theme picker" in text
        assert "Cycle theme" in text
        assert "theme switch ▸ voidline" in text
        assert "deferred" in text
        assert "palette: `theme switch" not in text


def test_public_service_action_ledger_matches_registered_source(tmp_path: Path) -> None:
    ledger = _text("docs/contract-ledger.md")
    assert _text_ledger_block(
        ledger,
        "Public Glue and Athena action ledger",
    ) == _registered_service_actions(tmp_path)


def test_cross_service_message_ledger_matches_request_classes() -> None:
    ledger = _text("docs/contract-ledger.md")
    assert (
        _text_ledger_block(
            ledger,
            "Public cross-service message ledger",
        )
        == _public_requests()
    )


def test_architecture_envelope_list_matches_message_classes() -> None:
    """The ledger's copy of this list is guarded; this copy drifted without one."""
    import ast

    tree = ast.parse(_text("src/aws_tui/vm/messages.py"))
    envelopes = {
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and any(isinstance(base, ast.Name) and base.id == "_SelfSender" for base in node.bases)
    }
    architecture = _text("docs/architecture.md")
    start = architecture.index("Custom envelopes (defined in")
    block = architecture[start : architecture.index("\n\n", architecture.index("\n- ", start))]
    listed = set(re.findall(r"`([A-Z]\w+(?:Message|Request))`", block))
    assert listed == envelopes


def test_dependency_ledger_matches_locked_runtime_and_build_versions() -> None:
    lock = tomllib.loads(_text("uv.lock"))
    versions = {
        package["name"]: package["version"] for package in lock["package"] if "version" in package
    }
    project = tomllib.loads(_text("pyproject.toml"))
    ledger = _numbered_section(
        _text("docs/contract-ledger.md"),
        "2026-11-09 dependency maintenance pass",
    )

    # Read the pins from the table rows only: the prose also names tools that
    # uv.lock does not hold, such as the workflows' `uv==0.13.4`.
    table = "\n".join(line for line in ledger.splitlines() if line.startswith("|"))
    table_pins = dict(re.findall(r"`([A-Za-z0-9._-]+)==([^`]+)`", table))
    assert table_pins == {name: versions.get(name) for name in table_pins}
    missing = {
        "aiobotocore",
        "aiofiles",
        "aioboto3",
        "anyio",
        "botocore",
        "duckdb",
        "fonttools",
        "hatchling",
        "keyring",
        "mypy",
        "pip",
        "platformdirs",
        "pre-commit",
        "pyarrow",
        "pytest",
        "pytest-asyncio",
        "reactivex",
        "regex",
        "rich",
        "ruff",
        "sqlglot",
        "testcontainers",
        "textual",
        "textual-dev",
        "tomli-w",
        "vmx",
    } - table_pins.keys()
    assert not missing, f"locked versions absent from the ledger table: {sorted(missing)}"

    build_requirement = project["build-system"]["requires"][0]
    assert f"`build-system.requires` constrained to `{build_requirement}`" in ledger
    # Derive the S3Mock pin from the harness rather than restating it, so the
    # literal cannot agree with itself while the compose file moves on. The
    # docker-compose ecosystem only rewrites the compose file, so these four
    # sites are exactly what a dependabot bump splits apart.
    harness_image = _s3mock_image_from(_text("tests/integration/conftest.py"))
    assert f"`{harness_image}`" in ledger
    assert _s3mock_image_from(_text("scripts/test-services/s3/docker-compose.yml")) == harness_image
    assert harness_image in _text("docs/cookbook.md")


def test_sqlglot_range_is_capped_at_the_newest_fuzzed_release() -> None:
    """The read-only check is fuzzed per sqlglot release, so the range stops at the newest one.

    The ledger must name the declared range, so raising the cap cannot land without the
    ledger change that records the fuzz comparison of the new release.
    """
    project = tomllib.loads(_text("pyproject.toml"))
    (requirement,) = [
        dependency
        for dependency in project["project"]["dependencies"]
        if dependency.startswith("sqlglot")
    ]
    assert requirement == "sqlglot>=30.23.0,<30.42"
    section = re.sub(
        r"\s+",
        " ",
        _numbered_section(
            _text("docs/contract-ledger.md"),
            "2026-11-09 dependency maintenance pass",
        ),
    )
    assert f"`{requirement}`" in section
    assert "newest fuzzed release, 30.41.0" in section


def test_sqlglot_fuzz_comparison_is_runnable_from_the_ledger() -> None:
    """The ledger requires a fuzz comparison before a sqlglot update, so it must name a tool."""
    assert (ROOT / "scripts" / "sqlglot_fuzz.py").is_file()
    section = re.sub(
        r"\s+",
        " ",
        _numbered_section(
            _text("docs/contract-ledger.md"),
            "2026-11-09 dependency maintenance pass",
        ),
    )
    command = (
        ".venv/bin/python -P scripts/sqlglot_fuzz.py --control <scratch>/control"
        " --candidate <scratch>/candidate --count 250000"
    )
    assert command in section


def test_pre_commit_revisions_are_recorded_in_the_current_ledger_pass() -> None:
    """Every pinned hook rev must appear in the current ledger pass.

    A dependabot pre-commit bump touches only ``.pre-commit-config.yaml``. With
    nothing comparing that file to the ledger, the ruff-pre-commit ref silently
    drifted a whole release behind while every tier stayed green.
    """
    ledger = _numbered_section(
        _text("docs/contract-ledger.md"),
        "2026-11-09 dependency maintenance pass",
    )
    config = _text(".pre-commit-config.yaml")
    revisions = re.findall(r"^\s*rev:\s*([0-9a-f]{40})\b", config, flags=re.MULTILINE)

    assert revisions, "expected pinned 40-character hook revisions"
    missing = [rev for rev in revisions if rev not in ledger]
    assert not missing, f"pre-commit revs absent from the current ledger pass: {missing}"


def test_numbered_section_excludes_historical_dependency_decoys() -> None:
    ledger = "## 4. Old\n`package==1`\n\n## 5. Current\n`package==2`\n\n## 6. Next\n"

    current = _numbered_section(ledger, "Current")

    assert "`package==2`" in current
    assert "`package==1`" not in current


def test_s3_operation_ledger_matches_locked_model_contract() -> None:
    ledger = _numbered_section(
        _text("docs/contract-ledger.md"), "2026-10-17 dependency maintenance pass"
    )
    assert set(_text_ledger_block(ledger, "Exact S3 boto operation ledger")) == set(
        _MODELED_OPERATIONS["s3"]
    )


def test_credential_docs_match_keychain_reference_storage() -> None:
    security = re.sub(r"\s+", " ", _text("SECURITY.md"))
    cookbook = re.sub(r"\s+", " ", _text("docs/cookbook.md"))
    connections = re.sub(r"\s+", " ", _text("docs/connections.md"))
    ledger = re.sub(r"\s+", " ", _text("docs/contract-ledger.md"))

    assert "Settings form stores secrets in the OS keychain" in security
    assert "persists only a `keychain:` reference" in security
    assert "stores the secret fields in the OS keychain" in cookbook
    assert "persists only a `keychain:` reference" in cookbook
    assert "The in-TUI Settings form writes credentials to the OS keychain" in connections
    assert "keychain:aws-tui:connections/<url-escaped-name>" in connections
    assert "keychain:aws-tui:connection-revisions/<url-escaped-name>/0" in connections
    assert "keychain:aws-tui:connection-revisions/<url-escaped-name>/1" in connections
    assert 'credentials = "keychain:aws-tui:connections/s3mock-local"' in cookbook
    assert "under the namespaced service `aws-tui:<connection>`" not in connections
    assert "Production Settings saves store only" in ledger
    assert "two bounded revision slots" in ledger

    retired_claims = (
        "default written by the in-TUI add form",
        "That writes a `static` entry to `config.toml`",
        "Settings and first-run forms write credentials",
        "Settings and first-run saves store only",
    )
    combined = " ".join((security, cookbook, connections, ledger))
    for claim in retired_claims:
        assert claim not in combined


def test_consumed_aws_operations_and_inputs_exist_in_locked_botocore_models() -> None:
    session = botocore.session.get_session()
    for service_name, operations in _MODELED_OPERATIONS.items():
        model = session.get_service_model(service_name)
        assert operations <= set(model.operation_names)
        assert operations == _source_aws_operations(service_name)

    for (service_name, operation_name), members in _CONSUMED_INPUT_MEMBERS.items():
        operation = session.get_service_model(service_name).operation_model(operation_name)
        assert operation.input_shape is not None
        assert members <= set(operation.input_shape.members)


def test_emr_job_run_state_filter_matches_locked_model_constraint() -> None:
    model = botocore.session.get_session().get_service_model("emr-serverless")
    operation = model.operation_model("ListJobRuns")
    assert operation.input_shape is not None
    states = operation.input_shape.members["states"]
    assert states.metadata["max"] == 8
    assert set(states.member.enum) == {
        "SUBMITTED",
        "PENDING",
        "SCHEDULED",
        "RUNNING",
        "SUCCESS",
        "FAILED",
        "CANCELLING",
        "CANCELLED",
        "QUEUED",
    }


def test_workflow_metadata_avoids_stale_e2e_counts() -> None:
    workflow = _text(".github/workflows/ci.yml")
    assert re.search(r"name: e2e \(user journeys\)", workflow)
    assert not re.search(r"name: e2e \(\d+ user journeys\)", workflow)


def test_workflow_action_pins_are_recorded_in_the_contract_ledger() -> None:
    """Every SHA-pinned GitHub Action must appear verbatim in the ledger.

    ``docs/contract-ledger.md`` records the action refs as a consumed contract,
    but nothing compared that record to the workflows. A dependabot
    ``github-actions`` bump touches only ``.github/workflows/*.yml``, so the
    ``actions/deploy-pages`` ref drifted a patch release ahead of the ledger
    while every tier stayed green -- the same failure mode
    ``test_pre_commit_revisions_are_recorded_in_the_current_ledger_pass``
    already guards for pre-commit.
    """
    ledger = _text("docs/contract-ledger.md")
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows, "expected at least one workflow to audit"

    pins: dict[str, set[str]] = {}
    for workflow in workflows:
        for action, sha in re.findall(
            r"uses:\s*([A-Za-z0-9._/-]+)@([0-9a-f]{40})\b",
            workflow.read_text(encoding="utf-8"),
        ):
            pins.setdefault(f"{action}@{sha}", set()).add(workflow.name)

    assert pins, "expected SHA-pinned actions in the workflows"
    missing = {pin: sorted(files) for pin, files in pins.items() if pin not in ledger}
    assert not missing, f"action pins absent from docs/contract-ledger.md: {missing}"


def test_every_workflow_action_is_sha_pinned() -> None:
    """No workflow may float an action on a tag or branch ref.

    A floating ``@v4``/``@main`` ref is silently re-resolved on every run, which
    both defeats the ledger above and makes the build non-reproducible.
    """
    floating: dict[str, list[str]] = {}
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for line_number, line in enumerate(
            workflow.read_text(encoding="utf-8").splitlines(), start=1
        ):
            match = re.search(r"uses:\s*([A-Za-z0-9._/-]+@\S+)", line)
            if match and not re.fullmatch(r"[A-Za-z0-9._/-]+@[0-9a-f]{40}", match.group(1)):
                floating.setdefault(workflow.name, []).append(f"{line_number}: {match.group(1)}")
    assert not floating, f"actions not pinned to a 40-character commit SHA: {floating}"


def test_glue_get_job_runs_still_has_no_modeled_states_filter() -> None:
    """Pin the fact that makes Glue's run-state filter page-local.

    ``GlueClient.list_job_runs_page`` probes for a ``States`` request member and
    falls back to filtering one page locally when it is absent. On every
    botocore this project supports, the member is absent -- so the probe is
    permanently False and the fallback is the only live path, which is why a
    filtered page can render empty while matching runs sit on the next one.

    If this test starts failing, AWS added the member: the server-side filter
    just became live, and the fallback's page-local caveat can be dropped from
    ``domain/glue.py`` and the contract ledger.
    """
    model = botocore.session.get_session().get_service_model("glue")
    members = model.operation_model("GetJobRuns").input_shape.members

    assert set(members) == {"JobName", "MaxResults", "NextToken"}
    assert "States" not in members


def test_table_handoff_diagram_labels_the_registered_query_key() -> None:
    """The master said ``y``; ``y`` copies a reference and ``Q`` queries."""
    master = _text("docs/diagrams/table-handoff.html")
    labels = re.findall(r">([^<]*Query table in Athena)<", master)
    assert labels == ["Shift+Q · Query table in Athena"], labels
    assert "y · Query table in Athena" not in master


def test_known_gap_row_for_glue_job_runs_reflects_reachable_paging() -> None:
    """The §8 row once said the pager was unreachable; `glue.load_more` now reaches it."""
    ledger = _numbered_section(_text("docs/contract-ledger.md"), "Known model gaps")
    row = next(line for line in ledger.splitlines() if line.startswith("| `glue:GetJobRuns`"))
    assert "glue.load_more" in _default_binding_actions()
    assert "`glue.load_more`" in row
    assert "is not registered" not in row
    assert "unreachable rather than merely inconvenient" not in row


def test_emr_cancellation_documented_contract() -> None:
    service = _text("docs/services/emr-serverless.md")
    keys = _text("docs/keybindings.md")
    ledger = _text("docs/contract-ledger.md")
    for value in (
        "SUBMITTED",
        "PENDING",
        "SCHEDULED",
        "QUEUED",
        "RUNNING",
        "CANCELLING",
        "CANCELLED",
        "emr-serverless:CancelJobRun",
        "cancellation requested",
        "one attempt",
        "refresh",
    ):
        assert value in service
    assert "`emr.cancel`" in keys
    assert "`x`" in keys
    assert "`CancelJobRun`" in ledger
    for value in ("applicationId", "jobRunId", "total_max_attempts=1", "standard", "10", "60"):
        assert value in ledger


def test_s3_object_details_documented_read_only_contract() -> None:
    service = _text("docs/services/s3.md")
    keys = _text("docs/keybindings.md")
    ledger = _text("docs/contract-ledger.md")
    for value in (
        "Ctrl+O",
        "pane.object_details",
        "read-only",
        "Unavailable",
        "empty",
        "s3:GetObject",
        "s3:GetObjectTagging",
        "s3:GetObjectVersionTagging",
        "kms:Decrypt",
        "kms:GenerateDataKey",
        "ETag",
        "checksums",
        "Not\nperformed",
        "source or page replacement",
        "no per-row `head_object` or `get_object_tagging`",
        "without downloading",
        "mutating S3 call",
    ):
        assert value in service
    assert "`pane.object_details` | `ctrl+o`" in keys
    # Executable remaps are covered at the byte/parser/driver boundary by
    # test_documented_ansi_shortcuts and the S3 object-details integration tests.
    for value in (
        "ChecksumMode=ENABLED",
        "VersionId",
        "literal `null`",
        "checksum verification is not performed",
        "No content verification",
        "listing hot-path",
    ):
        assert value in ledger


def test_cloudwatch_operation_ledger_matches_reader_contract() -> None:
    ledger = _text("docs/contract-ledger.md")
    assert (
        set(_text_ledger_block(ledger, "Exact CloudWatch Logs operation ledger"))
        == _MODELED_OPERATIONS["logs"]
    )
    section = _numbered_section(ledger, "2026-10-06 EMR CloudWatch log reader")
    for required in (
        "100 pages",
        "200 streams",
        "10,000 events",
        "8 MiB",
        "30 seconds",
        "inclusive",
        "nextToken",
        "logStreamNames",
    ):
        assert required in section


def test_athena_reuse_nested_request_contract() -> None:
    model = botocore.session.get_session().get_service_model("athena")
    shape = model.operation_model("StartQueryExecution").input_shape
    reuse = shape.members["ResultReuseConfiguration"].members["ResultReuseByAgeConfiguration"]
    assert reuse.members["Enabled"].type_name == "boolean"
    age = reuse.members["MaxAgeInMinutes"]
    assert age.type_name == "integer"
    assert age.metadata["min"] == 0
    assert age.metadata["max"] == 10080


def test_emr_dashboard_consumed_request_and_response_contract() -> None:
    """Pin the new operation's exact consumed fields and locked SDK constraints."""
    fields = {"applicationId", "jobRunId", "attempt", "accessSystemProfileLogs"}
    assert _CONSUMED_INPUT_MEMBERS[("emr-serverless", "GetDashboardForJobRun")] == fields
    model = botocore.session.get_session().get_service_model("emr-serverless")
    operation = model.operation_model("GetDashboardForJobRun")
    shape = operation.input_shape
    assert shape is not None
    assert set(shape.members) == fields
    assert set(shape.required_members) == {"applicationId", "jobRunId"}
    for name in ("applicationId", "jobRunId"):
        assert shape.members[name].type_name == "string"
        assert shape.members[name].metadata == {"min": 1, "max": 64, "pattern": "[0-9a-z]+"}
    assert shape.members["attempt"].type_name == "integer"
    assert shape.members["attempt"].metadata["min"] == 1
    assert shape.members["accessSystemProfileLogs"].type_name == "boolean"
    output = operation.output_shape
    assert output is not None
    assert output.members["url"].type_name == "string"
    assert output.members["url"].metadata == {"min": 1, "max": 2048}
    ledger = _text("docs/contract-ledger.md")
    assert set(_text_ledger_block(ledger, "Exact EMR Serverless boto operation ledger")) == (
        _source_aws_operations("emr-serverless")
    )


def test_emr_dashboard_permission_and_action_reference() -> None:
    """Readers need the exact IAM action and remappable public action IDs."""
    permission = "emr-serverless:GetDashboardForJobRun"
    assert permission in _text("docs/services/emr-serverless.md")
    assert permission in _text("docs/contract-ledger.md")
    actions = _action_id_table_actions(_text("docs/keybindings.md"))
    assert actions.count("emr.dashboard.open") == 1
    assert actions.count("emr.dashboard.copy") == 1
