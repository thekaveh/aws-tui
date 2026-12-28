"""Smoke tests and public-documentation contract checks."""

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import botocore.session
import pytest
import yaml
from botocore import xform_name
from botocore.validate import validate_parameters

from aws_tui.domain.sql_policy import QueryRejectedError, ReadOnlySqlPolicy
from aws_tui.ui.widgets.glue.iceberg_view import _VIEW_LABELS as _ICEBERG_TAB_LABELS

REPO_ROOT = Path(__file__).parents[2]

ATHENA_BOTO_OPERATIONS = (
    "list_work_groups",
    "get_work_group",
    "list_data_catalogs",
    "list_databases",
    "list_table_metadata",
    "get_table_metadata",
    "list_query_executions",
    "get_query_execution",
    "batch_get_query_execution",
    "start_query_execution",
    "stop_query_execution",
    "get_query_results",
    "list_named_queries",
    "batch_get_named_query",
    "list_prepared_statements",
    "get_prepared_statement",
)

ATHENA_IAM_ACTIONS = {
    "".join(part.title() for part in operation.split("_")) for operation in ATHENA_BOTO_OPERATIONS
}

GLUE_BOTO_OPERATIONS = (
    "get_databases",
    "get_tables",
    "get_table",
    "get_partitions",
    "get_column_statistics_for_table",
    "get_jobs",
    "get_job_runs",
    "get_crawlers",
    "get_crawler",
    "get_crawler_metrics",
    "get_tags",
)

# The guides name the Iceberg tabs by the labels that the tab strip shows.
ICEBERG_VIEWS = tuple(label for view, label in _ICEBERG_TAB_LABELS.items() if view != "preview")


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def _squash(text: str) -> str:
    return " ".join(line.removeprefix("> ").strip() for line in text.splitlines() if line.strip())


def _fenced_block_after(text: str, marker: str, language: str) -> str:
    marker_pattern = r"\s+".join(re.escape(part) for part in marker.split())
    pattern = rf"{marker_pattern}.*?```{language}\n(.*?)\n```"
    match = re.search(pattern, text, flags=re.DOTALL)
    assert match is not None, f"missing {language} block after {marker!r}"
    return match.group(1)


def _sql_examples_after(text: str, marker: str) -> tuple[str, ...]:
    return tuple(
        line.strip()
        for line in _fenced_block_after(text, marker, "sql").splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    )


def _fenced_blocks(text: str, language: str) -> list[str]:
    """Return the bodies of every ```<language> fenced block in ``text``."""
    pattern = re.compile(rf"^```{re.escape(language)}\s*\n(.*?)^```", re.S | re.M)
    return [match.group(1) for match in pattern.finditer(text)]


def test_lifecycle_recipe_merges_into_the_existing_bucket_configuration() -> None:
    """``PutBucketLifecycleConfiguration`` replaces the whole configuration.

    A single-rule payload silently deletes every expiration and transition
    rule already on the bucket, so the recipe must fetch, merge, then put,
    and the JSON it ships must be literal JSON a reader can save verbatim.
    """
    connections = _read("docs/connections.md")
    section = connections.split("## 6. Recommended 1-Day MPU Abort Lifecycle Rule", 1)[1]
    section = section.split("\n## ", 1)[0]

    assert "```jsonc" not in section
    assert "get-bucket-lifecycle-configuration" in section
    assert "replaces the bucket's entire lifecycle configuration" in section
    assert "NoSuchLifecycleConfiguration" in section
    assert "|| echo '{\"Rules\": []}'" not in section
    json_blocks = _fenced_blocks(section, "json")
    assert json_blocks, "expected a literal JSON rule block"
    for block in json_blocks:
        parsed = json.loads(block)
        assert parsed["Rules"][0]["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}

    assert "|| { cat get-lifecycle.err; exit 1; }" in section
    assert 'map(select(.ID != "abort-incomplete-mpu"))' in section


def test_lifecycle_recipe_stops_before_put_on_auth_failure(tmp_path: Path) -> None:
    section = _read("docs/connections.md").split(
        "## 6. Recommended 1-Day MPU Abort Lifecycle Rule", 1
    )[1]
    recipe = _fenced_blocks(section, "bash")[0].replace("<name>", "test-bucket")
    stubs = """
aws() {
    case "$*" in
        *get-bucket-lifecycle-configuration*) echo AccessDenied >&2; return 1 ;;
        *) echo UNEXPECTED_AWS_WRITE; return 0 ;;
    esac
}
jq() { echo UNEXPECTED_MERGE; return 0; }
"""
    result = subprocess.run(
        ["bash"],
        input=stubs + recipe,
        text=True,
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "AccessDenied" in result.stdout
    assert "UNEXPECTED" not in result.stdout
    assert (tmp_path / "current-lifecycle.json").read_text() == ""
    assert not (tmp_path / "merged-lifecycle.json").exists()


@pytest.mark.skipif(shutil.which("jq") is None, reason="The lifecycle recipe merges with jq")
def test_lifecycle_recipe_puts_only_rules_and_keeps_the_minimum_object_size(
    tmp_path: Path,
) -> None:
    """The get output carries ``TransitionDefaultMinimumObjectSize`` next to ``Rules``.

    That value comes from a response header. The put document accepts only
    ``Rules``, so the recipe must leave the key out of the document and send
    it back as its own option: dropping it would reset a
    ``varies_by_storage_class`` bucket to the default.
    """
    section = _read("docs/connections.md").split(
        "## 6. Recommended 1-Day MPU Abort Lifecycle Rule", 1
    )[1]
    recipe = _fenced_blocks(section, "bash")[0].replace("<name>", "test-bucket")
    expire_logs = {
        "ID": "expire-logs",
        "Status": "Enabled",
        "Filter": {"Prefix": "logs/"},
        "Expiration": {"Days": 30},
    }
    (tmp_path / "get-response.json").write_text(
        json.dumps(
            {
                "TransitionDefaultMinimumObjectSize": "varies_by_storage_class",
                "Rules": [
                    expire_logs,
                    {
                        "ID": "abort-incomplete-mpu",
                        "Status": "Enabled",
                        "Filter": {},
                        "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
                    },
                ],
            }
        )
    )
    stubs = """
aws() {
    case "$*" in
        *get-bucket-lifecycle-configuration*) cat get-response.json; return 0 ;;
        *put-bucket-lifecycle-configuration*) printf '%s\\n' "$@" > put-args.txt; return 0 ;;
        *) echo UNEXPECTED_AWS_CALL; return 1 ;;
    esac
}
"""
    result = subprocess.run(
        ["bash"],
        input=stubs + recipe,
        text=True,
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "UNEXPECTED" not in result.stdout

    put_args = (tmp_path / "put-args.txt").read_text().splitlines()
    assert put_args[:2] == ["s3api", "put-bucket-lifecycle-configuration"]
    operation = (
        botocore.session.get_session()
        .get_service_model("s3")
        .operation_model("PutBucketLifecycleConfiguration")
    )
    members_by_option = {
        f"--{xform_name(name, '-')}": name for name in operation.input_shape.members
    }
    options = iter(put_args[2:])
    params: dict[str, object] = {}
    for option in options:
        value = next(options)
        if value.startswith("file://"):
            value = json.loads((tmp_path / value.removeprefix("file://")).read_text())
        params[members_by_option[option]] = value
    # Raises ParamValidationError for any key that the put does not accept.
    validate_parameters(params, operation.input_shape)

    assert params["Bucket"] == "test-bucket"
    assert params["TransitionDefaultMinimumObjectSize"] == "varies_by_storage_class"
    assert params["LifecycleConfiguration"] == {
        "Rules": [
            expire_logs,
            {
                "ID": "abort-incomplete-mpu",
                "Status": "Enabled",
                "Filter": {},
                "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
            },
        ]
    }


def test_pyyaml_available():
    import yaml

    assert yaml.safe_load("a: 1") == {"a": 1}


def test_package_metadata_tracks_quickstart_and_emr_clone_surface() -> None:
    pypi = _read("PYPI.md")
    domain_source = _read("src/aws_tui/domain/emr_serverless.py")
    keymap_source = _read("src/aws_tui/infra/keymap_store.py")

    # check_docs resolves repository anchors against actual headings.
    # The heading number is an editorial choice, not a package contract.
    assert "EMR Serverless" in pypi
    assert "`StartJobRun`" in _read("docs/services/emr-serverless.md")
    assert "async def start_job_run(" in domain_source
    assert '"emr.clone"' in keymap_source


def test_public_docs_cover_athena_read_only_contract() -> None:
    """Keep Athena's read-only and integrated behavior discoverable."""
    readme = _read("README.md")
    index = _read("docs/index.md")
    architecture = _read("docs/architecture.md")
    services = _read("docs/adding-a-service.md")
    connections = _read("docs/connections.md")
    cookbook = _read("docs/cookbook.md") + "\n" + _read("docs/services/athena.md")
    ledger = _read("docs/contract-ledger.md")
    keybindings = _read("docs/keybindings.md")
    releasing = _read("docs/RELEASING.md")
    changelog = _read("CHANGELOG.md")

    assert "Athena" in readme
    assert "Iceberg" in readme
    assert "Athena" in index
    assert "read-only SQL" in _squash(index)
    assert "AthenaPageVM" in architecture
    assert "AthenaService" in services
    assert "Athena is AWS-only" in connections
    assert "A root set operation may use `SELECT` or `VALUES` operands" in _squash(cookbook)
    assert "SHOW CREATE TABLE" in cookbook
    assert "EXPLAIN ANALYZE" in cookbook
    assert "result artifacts" in cookbook
    assert "bytes scanned" in cookbook
    assert "lakeformation:GetDataAccess" in cookbook
    assert "DATA_LOCATION_ACCESS" in cookbook
    assert "EnforceWorkGroupConfiguration" in cookbook
    assert "get_prepared_statement" in ledger
    assert "athena.execute" in keybindings
    assert "athena.open_result_location" in keybindings
    assert "| Stop query | `Esc` |" in keybindings
    assert (
        "Stop interrupts query submission or stops the active app-owned execution." in keybindings
    )
    assert "`Esc` interrupts query submission before an execution is available" in _squash(cookbook)
    assert "stops only an active app-owned execution started by this page" in _squash(cookbook)
    assert "Automated-only Athena `Esc` states" in _squash(releasing)
    assert "test_cancel_command_tracks_every_interruptible_query_phase" in releasing
    assert "test_explicit_cancel_stops_owned_query_and_marks_cancelled" in releasing
    assert "test_history_selection_reads_detail_without_granting_stop_authority" in releasing
    assert "test_escape_on_a_focused_closed_selector_stops_the_running_query" in releasing
    assert "interrupts query submission before an execution is available" not in _squash(releasing)
    assert "stops only the active app-owned execution started by this page" not in _squash(
        releasing
    )
    assert "can interrupt submission and stop only app-started active executions" in ledger
    assert "Athena" in releasing
    assert "Athena" in changelog
    assert (
        "read read"
        not in _squash(
            "\n".join(
                (
                    readme,
                    index,
                    architecture,
                    services,
                    connections,
                    cookbook,
                    ledger,
                    keybindings,
                    releasing,
                    changelog,
                )
            )
        ).lower()
    )


def test_athena_operation_ledger_and_minimum_iam_are_exact() -> None:
    ledger = _read("docs/contract-ledger.md")
    cookbook = _read("docs/cookbook.md")
    client_source = _read("src/aws_tui/domain/athena.py")

    operation_block = _fenced_block_after(
        ledger,
        "Exact boto operation ledger (16)",
        "text",
    )
    assert tuple(operation_block.splitlines()) == ATHENA_BOTO_OPERATIONS
    tree = ast.parse(client_source)
    artifact = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "iter_result_artifact"
    )
    artifact_source = ast.get_source_segment(client_source, artifact)
    assert artifact_source is not None
    artifact_operations = set(re.findall(r"await client\.([a-z_]+)", artifact_source))
    assert artifact_operations == {"head_object", "get_object"}
    assert set(re.findall(r"await client\.([a-z_]+)", client_source)) == (
        set(ATHENA_BOTO_OPERATIONS) | artifact_operations
    )

    policy = json.loads(
        _fenced_block_after(
            cookbook,
            "minimum Athena API policy used by aws-tui",
            "json",
        )
    )
    actions = {
        action.removeprefix("athena:")
        for statement in policy["Statement"]
        for action in statement["Action"]
    }
    assert actions == ATHENA_IAM_ACTIONS


def test_athena_permissions_and_output_modes_are_pinned_to_aws_contracts() -> None:
    cookbook = _read("docs/cookbook.md")
    ledger = _read("docs/contract-ledger.md")
    client_source = _read("src/aws_tui/domain/athena.py")
    runner_source = _read("src/aws_tui/domain/athena_runner.py")
    query_vm_source = _read("src/aws_tui/vm/athena/query_vm.py")
    normalized = _squash(cookbook)

    required_facts = (
        "`lakeformation:GetDataAccess`",
        "`DATA_LOCATION_ACCESS` permits creating or altering Data Catalog resources",
        "`s3:GetObject` on every underlying source-data object",
        "`s3:ListBucketMultipartUploads`",
        "`s3:AbortMultipartUpload`",
        "`s3:ListMultipartUploadParts`",
        "Source data encrypted with a customer managed KMS key requires `kms:Decrypt`",
        "customer-managed S3 results, require `kms:GenerateDataKey` and `kms:Decrypt`",
        "Managed results do not create a customer S3 result artifact",
        "available through Athena for 24 hours",
        "managed results do not support result reuse",
        "aws-tui continues to page rows with `GetQueryResults`",
        "**Open Athena result in S3** remains on Athena",
        "workgroup-enforced customer S3 output",
    )
    for fact in required_facts:
        assert fact in normalized

    for fact in (
        "`AthenaClient.start_query(...)` accepts an optional `output_location`",
        "adds `ResultConfiguration.OutputLocation` only when its caller supplies that value",
        "The shipped `AthenaQueryVM` query runner does not supply `output_location`",
        "relies on the selected workgroup's enforced customer S3 or Athena managed-results configuration",
    ):
        assert fact in _squash(ledger)

    assert "if output_location is not None:" in client_source
    assert 'kwargs["ResultConfiguration"]' in client_source
    runner_tree = ast.parse(runner_source)
    start_calls = [
        node
        for node in ast.walk(runner_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "start_query"
    ]
    assert start_calls
    for call in start_calls:
        keywords = {keyword.arg for keyword in call.keywords}
        assert "request_token" in keywords
        assert keywords <= {"request_token", "result_reuse_max_age_minutes"}
    query_vm_tree = ast.parse(query_vm_source)
    runner_calls = [
        node
        for node in ast.walk(query_vm_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "start"
    ]
    assert runner_calls
    for call in runner_calls:
        keywords = {keyword.arg for keyword in call.keywords}
        assert "request_token" in keywords
        assert keywords <= {"request_token", "result_reuse_max_age_minutes"}


def test_athena_sql_grammar_matches_policy_tests() -> None:
    cookbook = _read("docs/cookbook.md") + "\n" + _read("docs/services/athena.md")
    normalized = _squash(cookbook)
    policy = ReadOnlySqlPolicy()

    required_contracts = (
        "`SHOW DATABASES|SCHEMAS [IN catalog] [LIKE 'pattern']`",
        "`SHOW TABLES [IN [catalog.]database] ['pattern']`",
        "`SHOW COLUMNS FROM|IN table`",
        "`SHOW PARTITIONS table`",
        "`SHOW TBLPROPERTIES table [('property')]`",
        "`SHOW VIEWS [IN [catalog.]database] [LIKE 'pattern']`",
        "property selector is a string literal only",
        "one- or two-part table name",
        "literal string or number equality",
        "`'$elem$'`, `'$key$'`, or `'$value$'`",
        "`FORMAT GRAPHVIZ|JSON|TEXT`",
        "`TYPE DISTRIBUTED|IO|LOGICAL|VALIDATE`",
        "at most once each",
        "A root `SELECT` may contain a `VALUES` relation",
        "A root set operation may use `SELECT` or `VALUES` operands",
        "`operation [ALL|DISTINCT] BY NAME [ON (column-list)]`",
        "`operation [ALL|DISTINCT] [STRICT] CORRESPONDING [(ON|BY) (column-list)]`",
        "does not resolve or validate matching column names",
        "A standalone `VALUES` root is rejected",
    )
    for contract in required_contracts:
        assert contract in normalized

    expected_accepted = (
        "SELECT orderkey FROM analytics.orders LIMIT 10",
        "SELECT * FROM (VALUES (1), (2)) AS samples(value)",
        "SELECT 1 UNION ALL VALUES (2)",
        "SELECT a, b FROM left_relation UNION BY NAME SELECT a, b FROM right_relation",
        "SELECT a, b FROM left_relation UNION ALL BY NAME ON (a, b) SELECT a, b FROM right_relation",
        "SELECT a, b FROM left_relation UNION DISTINCT BY NAME ON (a, b) SELECT a, b FROM right_relation",
        "SELECT a, b FROM left_relation UNION CORRESPONDING SELECT a, b FROM right_relation",
        "SELECT a, b FROM left_relation UNION ALL CORRESPONDING ON (a, b) SELECT a, b FROM right_relation",
        "SELECT a, b FROM left_relation UNION DISTINCT CORRESPONDING BY (a, b) SELECT a, b FROM right_relation",
        "SELECT a, b FROM left_relation UNION STRICT CORRESPONDING ON (a, b) SELECT a, b FROM right_relation",
        "VALUES (1) INTERSECT SELECT 1",
        "VALUES (1) EXCEPT VALUES (2)",
        "SHOW DATABASES IN AwsDataCatalog LIKE 'analytics*'",
        "SHOW SCHEMAS",
        "SHOW TABLES IN AwsDataCatalog.analytics '*logs'",
        "SHOW COLUMNS FROM AwsDataCatalog.analytics.orders",
        "SHOW COLUMNS FROM orders FROM AwsDataCatalog.analytics",
        "SHOW PARTITIONS AwsDataCatalog.analytics.orders",
        "SHOW TBLPROPERTIES analytics.orders('comment')",
        "SHOW TBLPROPERTIES `orders table`('comment')",
        "SHOW VIEWS IN AwsDataCatalog.analytics LIKE 'orders*'",
        "DESCRIBE FORMATTED analytics.orders",
        "DESCRIBE analytics.orders PARTITION (`event date` = '2026-07-25', shard = 7) payload.'$elem$'.field",
        "EXPLAIN (TYPE VALIDATE, FORMAT GRAPHVIZ) SELECT 1",
        "EXPLAIN (TYPE IO, FORMAT TEXT) DESCRIBE analytics.orders payload.'$key$'.'$value$'",
    )
    expected_rejected = (
        "VALUES (1), (2)",
        "SELECT 1; SELECT 2",
        "SELECT * FROM TABLE(sequence(1, 3))",
        "SHOW CREATE TABLE analytics.orders",
        "SHOW COLUMNS",
        "SHOW TABLES IN analytics LIKE 'orders*'",
        "SHOW TBLPROPERTIES analytics.orders(comment)",
        "SHOW TBLPROPERTIES analytics.orders(`comment`)",
        "SELECT a FROM left_relation UNION BY NAME ALL SELECT a FROM right_relation",
        "SELECT a FROM left_relation UNION CORRESPONDING DISTINCT SELECT a FROM right_relation",
        "DESCRIBE AwsDataCatalog.analytics.orders",
        "DESCRIBE orders PARTITION (shard > 1)",
        "DESCRIBE orders payload.'$unknown$'",
        "EXPLAIN ANALYZE SELECT 1",
        "EXPLAIN (FORMAT YAML) SELECT 1",
        "EXPLAIN (TYPE IO, TYPE LOGICAL) SELECT 1",
        "CREATE TABLE copy AS SELECT * FROM analytics.orders",
        "INSERT INTO archive SELECT * FROM analytics.orders",
        "UNLOAD (SELECT 1) TO 's3://example/results/'",
        "CALL system.runtime.kill_query()",
        "/* /* */ DROP TABLE t -- */ DESCRIBE x",
    )
    accepted = _sql_examples_after(cookbook, "Accepted examples (one statement per line)")
    rejected = _sql_examples_after(cookbook, "Rejected examples (one statement per line)")
    assert accepted == expected_accepted
    assert rejected == expected_rejected

    for sql in accepted:
        assert policy.validate(sql) == sql
    for sql in rejected:
        with pytest.raises(QueryRejectedError):
            policy.validate(sql)


def test_athena_release_framing_and_smoke_match_prepared_minor_release() -> None:
    readme = _read("README.md")
    pypi = _read("PYPI.md")
    changelog = _read("CHANGELOG.md")
    releasing = _read("docs/RELEASING.md")
    normalized_releasing = _squash(releasing)
    version = _read("src/aws_tui/version.py")

    # Availability belongs in entry copy; release targets belong in history
    # and the release procedure. Do not force version transitions into README.
    for entry in (readme, pypi):
        assert "no aws-tui package is published on PyPI" in _squash(entry)
    assert "published v0.8.0 package" not in _squash(pypi)
    assert "Glue, Athena, and Iceberg integration are minor-version feature work in 0.9.0" in (
        _squash(changelog)
    )
    assert len(re.findall(r"^## \[0\.9\.0\] - \d{4}-\d{2}-\d{2}$", changelog, re.MULTILINE)) == 1
    assert "## [0.8.0] - Pending" not in changelog
    assert "[0.9.0]: https://github.com/thekaveh/aws-tui/compare/v0.7.0...v0.9.0" in changelog
    assert "package publication remains pending" in _squash(changelog)
    assert "will either ship as v0.8.1" not in changelog
    assert "Glue, Athena, and Iceberg integration are minor-version feature work" in (
        normalized_releasing
    )
    for step in (
        "execute `SELECT 1`",
        "reject an unsafe statement before dispatch",
        "page results when a continuation is available",
        "Query and History surfaces",
        "exact S3 artifact",
    ):
        assert step in normalized_releasing
    for step in (
        "at least two demo profiles",
        "forward focus ring",
        "reverse focus ring",
        "`Tab` / `Shift+Tab` to focus the bordered source selector",
        "press `Enter` or `Space` to open it",
        "choose another demo profile",
        "press `Enter` to commit",
        "verify the exact connection name and region changed as selected",
        "Glue `Shift+F` / `Shift+G`",
        "Athena `Shift+W` / `Shift+C` / `Shift+D`",
        "contextual command palette",
        "wrong-service commands are absent",
        "typed clipboard",
        "copy the selected table reference",
        "insert the copied table reference in Athena under the same source",
        "refuse a copied reference from another source",
        "editor, typed clipboard, and active profile are unchanged",
    ):
        assert step.casefold() in normalized_releasing.casefold()
    from aws_tui.version import __version__

    # The newest dated heading is the release being cut, so the expected version
    # follows each release without a test edit.
    newest_dated = re.search(
        r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}$", changelog, re.MULTILINE
    )
    assert newest_dated is not None
    expected_version = newest_dated.group(1)
    assert __version__ == expected_version
    assert f'__version__ = "{expected_version}"' in version


def test_release_docs_describe_the_mandatory_publish_gates() -> None:
    releasing = _squash(_read("docs/RELEASING.md"))
    homebrew = _squash(_read("docs/homebrew-bootstrap.md"))

    assert "mandatory `platform-tests` gate" in releasing
    assert "macOS and Windows" in releasing
    assert "lowest-supported-dependencies" in releasing
    assert "lowest-direct" in releasing
    assert "Textual/app construction" in releasing
    assert "tomli-w configuration round trips" in releasing
    assert "release candidate is staged" not in homebrew
    assert "v0.9.0 source is prepared" in homebrew


def test_athena_canonical_surfaces_and_diagram_match_current_tree() -> None:
    manifest = yaml.safe_load(_read("docs/manifest.yaml"))
    index = _read("docs/index.md")
    architecture = _read("docs/architecture.md")
    diagram = _read("docs/diagrams/architecture.html")
    deployment = _read("docs/diagrams/deployment.html")
    lifecycle = _read("docs/diagrams/lifecycle.html")
    public_docs = "\n".join(
        _read(path)
        for path in (
            "README.md",
            "docs/index.md",
            "docs/architecture.md",
            "docs/adding-a-service.md",
            "docs/cookbook.md",
        )
    )

    assert manifest["sections"][0]["source"] == "docs/index.md"
    assert manifest["diagrams"] == [
        {"id": "architecture", "master": "docs/diagrams/architecture.html"},
        {"id": "operations-flow", "master": "docs/diagrams/operations-flow.html"},
        {"id": "deployment", "master": "docs/diagrams/deployment.html"},
        {"id": "lifecycle", "master": "docs/diagrams/lifecycle.html"},
        {"id": "table-handoff", "master": "docs/diagrams/table-handoff.html"},
        {"id": "operation-states", "master": "docs/diagrams/operation-states.html"},
    ]
    for service in ("S3", "EMR Serverless", "AWS Glue", "Amazon Athena"):
        assert service in index
        assert service in diagram
    for layer in ("TEXTUAL VIEW", "VIEWMODEL / VMX", "SERVICE", "DOMAIN", "INFRA"):
        assert layer in diagram
    assert "await hosted VM shutdown" in diagram
    assert "then dispose outgoing VM" in diagram
    assert "exact connection + region" in diagram
    assert "Prior content stays authoritative" in lifecycle
    assert "Construct candidate tree" in lifecycle
    assert "Drain + adopt candidate" in lifecycle
    assert "shutdown · dispose" in lifecycle
    assert "shutdown · destruct · dispose" not in lifecycle
    assert "Dispose subscriptions + VM tree" in lifecycle
    assert "Flush + close logs" in lifecycle
    assert lifecycle.index("Dispose subscriptions + VM tree") < lifecycle.index(
        "Flush + close logs"
    )
    assert "Root clears content" not in lifecycle
    assert "old tree drains before rebuild" not in lifecycle
    assert "Rebuild prior service" not in lifecycle
    assert "DualPane" in diagram
    assert "service_view_factory.py" in diagram
    assert "S3Page" not in diagram
    assert "S3-compatible requests use their configured endpoint and credential reference" in (
        deployment
    )
    assert "Each request uses one explicit connection name, profile, and region" not in deployment
    assert "S3 root is the code-backed `DualPane`" in architecture
    assert "`ServiceSelectionStore` is a VM-layer type" in architecture
    alt_match = re.search(r"!\[([^\]]+)\]\(diagrams/img/architecture\.png\)", architecture)
    assert alt_match is not None
    alt_text = alt_match.group(1)
    for phrase in (
        "five-layer architecture",
        "Glue and Athena VM trees",
        "shared TableRef and QueryContext models",
        "AWS Glue, Athena, S3, and Lake Formation boundary",
    ):
        assert phrase in alt_text
    for nonvisual_detail in (
        "ContextPicker",
        "ServiceTabStrip",
        "CopyTableReferenceRequest",
        "TableClipboardVM",
        "navigation messages",
    ):
        assert nonvisual_detail not in alt_text
    assert "hosted vm shutdown is awaited before disposal" in _squash(architecture).casefold()
    assert "Domain adapters perform the runtime AWS and filesystem I/O" in _squash(architecture)
    assert (
        "Infrastructure owns credentials, configuration, OS-backed stores and the `AwsSession` client contexts"
        in _squash(architecture)
    )
    assert "`S3Service` and `EmrServerlessService` build their own `aioboto3` sessions" in _squash(
        architecture
    )
    for inaccurate_claim in (
        "Infrastructure owns sessions, credentials, configuration, SDK client construction",
        "AwsSessionFactory",
        "The only layer that touches the OS, AWS APIs, the file system, or the macOS keychain",
        "only layer touching external systems",
        "Infrastructure owns external I/O",
    ):
        assert inaccurate_claim not in f"{architecture}\n{diagram}"
    for current_claim in (
        "IcebergInspector",
        "OpenAthenaTableRequest",
        "OpenGlueTableRequest",
        "generated SQL in the editor but does not execute it",
        "ContextPicker",
        "ServiceTabStrip",
        "TableClipboardVM",
        "CopyTableReferenceRequest",
    ):
        assert current_claim in _squash(public_docs)
    for diagram_claim in (
        "ContextPicker",
        "ServiceTabStrip",
        "TableClipboardVM",
        "CopyTableReferenceRequest",
        "copy quoted table ref",
        "same-source insert",
    ):
        assert diagram_claim in diagram


def test_service_guide_uses_current_test_layout_and_avoids_pr_chronology() -> None:
    services = _read("docs/adding-a-service.md")

    assert "tests/integration/services/<name>/" not in services
    assert "tests/integration/test_<name>_*.py" in services
    assert "full icon saga" not in services
    assert "PR #76" not in services


def test_glue_and_athena_palette_only_actions_are_not_default_bindings() -> None:
    keybindings = _read("docs/keybindings.md")
    keymap = _read("src/aws_tui/infra/keymap_store.py")

    for action in ("glue.open_s3_location", "athena.open_result_location"):
        assert f"`{action}` is palette-only" in keybindings
        assert f'"{action}"' not in keymap.partition("DEFAULT_BINDINGS")[2].partition("}")[0]


def test_public_docs_cover_integrated_iceberg_workflow() -> None:
    """Keep the complete Glue-to-Athena-to-S3 workflow on public surfaces."""
    readme = _read("README.md")
    index = _read("docs/index.md")
    architecture = _read("docs/architecture.md")
    services = _read("docs/adding-a-service.md")
    connections = _read("docs/connections.md")
    cookbook = _read("docs/cookbook.md")
    ledger = _read("docs/contract-ledger.md")
    keybindings = _read("docs/keybindings.md")
    releasing = _read("docs/RELEASING.md")
    changelog = _read("CHANGELOG.md")
    normalized_cookbook = _squash(cookbook)

    for page in (readme, index, architecture, services, cookbook, changelog):
        assert "Iceberg" in page
    assert "resolver order" in connections
    assert "connection name and region" in connections
    assert "exact source" in _squash(connections).casefold()
    assert "`:` opens the command palette" in normalized_cookbook
    assert (
        "`Switch source` command invokes `app.swap_source` and cycles resolver order"
        in normalized_cookbook
    )
    assert "Use `Tab` / `Shift+Tab` to focus the bordered source selector" in normalized_cookbook
    assert "press `Enter` or `Space` to open it" in normalized_cookbook
    assert "opens the help overlay" not in _squash(cookbook).casefold()
    assert "Glue → Athena" in cookbook
    assert "copy table reference" in _squash(cookbook).casefold()
    assert "insert copied table reference" in _squash(cookbook).casefold()
    assert '"pane.copy" = "o"' in keybindings
    assert '"pane.copy" = "ctrl+y"' not in keybindings
    assert 'pane.copy = "y"' not in f"{readme}\n{cookbook}\n{keybindings}\n{changelog}"
    assert "FOR VERSION AS OF" in cookbook
    assert "never executes generated queries automatically" in normalized_cookbook
    assert "metadata-query costs" in normalized_cookbook
    assert "read-only" in normalized_cookbook
    assert "Lake Formation" in cookbook
    assert "partial failure" in normalized_cookbook
    assert "demo-dev" in cookbook
    assert "demo-prod" in cookbook
    assert "demo-shared" in cookbook
    assert len(ICEBERG_VIEWS) == 6
    for view in ICEBERG_VIEWS:
        assert f"**{view}**" in cookbook
    for action in (
        "glue.query_in_athena",
        "glue.time_travel_in_athena",
        "athena.open_in_glue",
        "athena.open_result_location",
    ):
        assert action in ledger
        assert action in keybindings
    for message in ("OpenAthenaTableRequest", "OpenGlueTableRequest"):
        assert message in architecture
        assert message in ledger
    assert "IcebergInspector" in architecture
    assert "Iceberg" in releasing
    assert "exercise Load more and Retry" not in releasing
    assert "verify a failure in one tab leaves another successful tab intact" not in releasing
    for automated_test in (
        "tests/integration/test_demo_mode.py",
        "tests/unit/vm/glue/test_iceberg_vm.py",
        "tests/unit/ui/glue/test_iceberg_view.py",
    ):
        assert automated_test in releasing
    inspection = next(
        line for line in ledger.splitlines() if line.startswith("| Iceberg metadata inspection |")
    )
    assert "dynamic partitions use `SELECT *` without ordering" in inspection
    assert "one lookahead row" in inspection


def test_glue_operation_ledger_matches_domain_adapter_exactly() -> None:
    ledger = _read("docs/contract-ledger.md")
    glue_source = _read("src/aws_tui/domain/glue.py")

    operation_block = _fenced_block_after(
        ledger,
        "Exact Glue boto operation ledger (11)",
        "text",
    )
    assert tuple(operation_block.splitlines()) == GLUE_BOTO_OPERATIONS
    assert set(re.findall(r"await client\.([a-z_]+)", glue_source)) == {
        *GLUE_BOTO_OPERATIONS,
        "get_caller_identity",
    }
    sts_block = _fenced_block_after(
        ledger,
        "Exact STS boto operation ledger (1)",
        "text",
    )
    assert tuple(sts_block.splitlines()) == ("get_caller_identity",)


def test_unreleased_changelog_allows_develop_before_main_promotion() -> None:
    changelog = _read("CHANGELOG.md")
    # Stop at a subsection or release, including an Unreleased with no subsection.
    unreleased_intro = re.split(
        r"\n(?:### |## \[)", changelog.split("\n## [Unreleased]", maxsplit=1)[1], maxsplit=1
    )[0]
    assert "may reside on ``develop`` before promotion to ``main``" in unreleased_intro
    assert "does not by itself claim that every entry has landed on ``main``" in unreleased_intro
    assert "These changes have landed on ``main``" not in unreleased_intro
    assert "unpublished 0.8" not in unreleased_intro


def test_every_test_directory_holding_modules_is_an_importable_package() -> None:
    """A test directory without ``__init__.py`` gets its modules imported twice.

    ``tests/unit/vm/athena/test_page_vm.py`` is imported by package path from
    four other tiers. While that directory lacked a marker, one pytest session
    held both ``test_page_vm`` and ``tests.unit.vm.athena.test_page_vm`` — the
    module body ran twice and its ``PageClient`` was two unrelated classes, so a
    cross-boundary ``isinstance`` check was silently false. The bug is invisible
    in test results, which is why it needs a structural guard rather than a
    behavioural one.
    """
    tests_root = REPO_ROOT / "tests"
    missing = sorted(
        str(directory.relative_to(REPO_ROOT))
        for directory in tests_root.rglob("*")
        if directory.is_dir()
        and directory.name != "__pycache__"
        and "__pycache__" not in directory.parts
        and "__snapshots__" not in directory.parts
        and any(directory.glob("test_*.py"))
        and not (directory / "__init__.py").exists()
    )

    assert missing == [], (
        "test directories containing modules but no __init__.py; pytest will "
        f"import their modules twice under two names: {missing}"
    )


def test_no_test_module_hand_copies_the_built_in_theme_list() -> None:
    """Three modules each kept their own literal copy of ``BUILTIN_NAMES``.

    A hand-copied list does not fail when it drifts. Adding a built-in theme
    just shrinks the parametrization: the remaining cases still pass, the new
    theme is never rendered, and nothing reports the gap. Every list is now
    derived from ``ThemeStore.BUILTIN_NAMES``, so pin that.
    """
    from aws_tui.infra.theme_store import ThemeStore

    # Two names identify a copy of the list rather than an incidental
    # single-theme reference (a targeted regression test is legitimate). They
    # are assembled rather than written out so this guard does not flag itself.
    sentinels = ("gruvbox" + "-dark", "solarized" + "-light")
    offenders = []
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        if "__snapshots__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if all(f'"{name}"' in text for name in sentinels):
            offenders.append(str(path.relative_to(REPO_ROOT)))

    assert offenders == [], (
        "test modules embedding a literal copy of ThemeStore.BUILTIN_NAMES "
        f"({len(ThemeStore.BUILTIN_NAMES)} themes); derive it instead: {offenders}"
    )


def test_testpypi_rehearsal_uses_the_seeded_environment_pip() -> None:
    """``uv venv`` creates no pip; a bare ``pip`` resolves to some other install."""
    releasing = _read("docs/RELEASING.md")
    section = releasing.split("## 2. Rehearsing the TestPyPI Pipeline", 1)[1]
    section = section.split("\n## ", 1)[0]
    bash = "\n".join(_fenced_blocks(section, "bash"))

    assert "uv venv --seed" in bash
    assert "/tmp/aws-tui-dry/bin/python -m pip download" in bash
    assert "/tmp/aws-tui-dry/bin/python -m pip install" in bash
    assert "/tmp/aws-tui-dry/bin/aws-tui --version" in bash
    for line in bash.splitlines():
        assert not line.lstrip().startswith("pip "), f"bare pip invocation: {line!r}"
        assert "source /tmp/aws-tui-dry" not in line


def test_release_recipe_cuts_on_develop_and_promotes_to_main() -> None:
    """CONTRIBUTING reserves ``main`` for promotion PRs from ``develop``.

    The routine-release recipe branched from ``main`` directly, so following
    it produced a release that omitted every unpromoted ``develop`` commit and
    contradicted the branch policy the same repository publishes.
    """
    releasing = _read("docs/RELEASING.md")
    routine = releasing.split("## 1. Routine release", 1)[1].split("### 1.1.", 1)[0]
    bash = "\n".join(_fenced_blocks(routine, "bash"))

    assert "git checkout develop && git pull --ff-only" in bash
    assert "git checkout -b release/vX.Y.Z" in bash
    assert "git checkout main" not in bash
    assert "--base develop" in bash
    assert "promotion PR from `develop` to `main`" in routine
    assert "merge commit" in routine
    assert "never squash" in routine

    contributing = _read("CONTRIBUTING.md")
    assert "Reserve `main`" in contributing
    assert "release-promotion PRs from `develop`" in contributing

    assert "Fix forward on `main`" not in releasing
    assert "open promotion PR develop → main" in releasing


def test_environment_variable_references_point_at_the_configuration_page() -> None:
    """Environment reference links target the canonical configuration page."""
    readme = _read("README.md")
    platforms = _read("docs/platforms.md")
    configuration = _read("docs/configuration.md")

    assert "## Environment variables" not in readme
    assert 'README\'s "Environment variables"' not in platforms
    assert "configuration.md#2-environment-variables" in platforms
    assert "## 2. Environment variables" in configuration


def test_emr_log_custom_keybinding_example_has_no_collisions() -> None:
    """Copying the documented overlay must preserve its selected shortcuts."""
    import tomllib

    from aws_tui.infra.keymap_store import KeymapStore

    section = (
        _read("docs/keybindings.md")
        .split("### 2.2. EMR log destination and follow bindings", 1)[1]
        .split("\n## ", 1)[0]
    )
    for example in _fenced_blocks(section, "toml"):
        overlay = tomllib.loads(example)["keybindings"]
        keymap = KeymapStore(overlay=overlay)
        for action, keys in overlay.items():
            assert keymap.resolve(action) == tuple(keys)


def test_source_cycle_example_states_the_resolver_order() -> None:
    """``ConnectionResolver.list()`` returns ``[*explicit, *autos]``.

    Explicit ``[connections.*]`` entries come first in config order whatever
    their kind, then auto-discovered AWS profiles not shadowed by an explicit
    entry. The example grouped every AWS profile before every s3-compatible
    endpoint, which is not an order the resolver can produce when an explicit
    s3-compatible entry exists alongside discovered profiles.
    """
    connections = _read("docs/connections.md")
    section = connections.split("## 4. Switching between connections at runtime", 1)[1]
    section = section.split("\n## ", 1)[0]

    assert "ring starts with `local`, followed by explicit `[connections.*]` entries" in section
    assert "in config-file order and regardless of kind" in section
    assert (
        "Auto-discovered AWS profiles from `~/.aws/config` and `~/.aws/credentials` follow"
        in section
    )
    assert "shadow" in section
    assert "→ ... (every other AWS profile)" not in section
