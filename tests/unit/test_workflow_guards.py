from __future__ import annotations

import shlex
import tomllib
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _workflow(path: str) -> dict[str, Any]:
    return yaml.safe_load((REPO_ROOT / path).read_text(encoding="utf-8"))


def test_workflows_require_explicit_manual_dispatch() -> None:
    """Local-only verification must not start unsolicited hosted jobs."""
    for workflow_path in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
        workflow = _workflow(str(workflow_path))
        assert set(workflow[True]) == {"workflow_dispatch"}, workflow_path.name


def _step(workflow: dict[str, Any], job: str, name: str) -> dict[str, Any]:
    for step in workflow["jobs"][job]["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"missing workflow step {job!r} / {name!r}")


def _assert_hashed_audit_pair(workflow_path: str, job: str) -> None:
    workflow = _workflow(workflow_path)
    export_run = _step(workflow, job, "export locked requirements")["run"]
    audit_run = _step(workflow, job, "pip-audit (locked dependencies)")["run"]

    assert "--no-emit-project" in export_run
    assert "--no-hashes" not in export_run
    assert "--python" in export_run
    assert "--all-groups" in export_run
    # ``--all-groups`` covers dependency GROUPS only, so an optional-dependency
    # extra is invisible to the audit without this. The `duckdb` extra was the
    # repo's first, and it went unaudited until this assertion existed.
    assert "--all-extras" in export_run
    assert "--require-hashes" in audit_run
    assert "--disable-pip" in audit_run
    assert "--python" in audit_run


def _matrix_values(workflow_path: str, job: str, key: str) -> list[str]:
    workflow = _workflow(workflow_path)
    return list(workflow["jobs"][job]["strategy"]["matrix"][key])


def _assert_supported_python_loop(run: str) -> None:
    assert "for py in 3.11 3.12 3.13; do" in run


def _executable_lines(run: str) -> list[str]:
    return [
        line.strip()
        for line in run.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _assert_step_has_command(
    workflow: dict[str, Any],
    job: str,
    name: str,
    command_prefix: str,
    *needles: str,
) -> None:
    run = _step(workflow, job, name)["run"]
    assert any(
        line.startswith(command_prefix) and all(needle in line for needle in needles)
        for line in _executable_lines(run)
    ), f"missing executable {command_prefix!r} line in {job!r} / {name!r}"


def test_every_workflow_job_has_a_bounded_timeout() -> None:
    for workflow_path in (
        ".github/workflows/ci.yml",
        ".github/workflows/pages.yml",
        ".github/workflows/release.yml",
    ):
        workflow = _workflow(workflow_path)
        for job_name, job in workflow["jobs"].items():
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int), f"{workflow_path}:{job_name} has no timeout"
            assert 1 <= timeout <= 60, f"{workflow_path}:{job_name} timeout is unbounded"


def test_ci_dependency_audit_keeps_locked_hashes() -> None:
    _assert_hashed_audit_pair(".github/workflows/ci.yml", "security")
    assert _matrix_values(".github/workflows/ci.yml", "security", "python") == [
        "3.11",
        "3.12",
        "3.13",
    ]


def test_ci_pytest_tiers_stay_wired() -> None:
    workflow = _workflow(".github/workflows/ci.yml")
    assert workflow["jobs"]["unit"]["timeout-minutes"] == 30
    assert workflow["jobs"]["integration"]["timeout-minutes"] == 20
    assert workflow["jobs"]["coverage"]["timeout-minutes"] == 30

    _assert_step_has_command(
        workflow,
        "unit",
        "pytest (unit + in-process integration)",
        "uv run",
        "--python ${{ matrix.python }}",
        "pytest",
        "tests/unit",
        "tests/integration",
    )
    _assert_step_has_command(
        workflow,
        "integration",
        "pytest (integration tier)",
        "uv run",
        "pytest",
        "tests/integration",
        "-m integration",
    )
    _assert_step_has_command(
        workflow,
        "coverage",
        "pytest coverage (unit + in-process integration)",
        "uv run",
        "--python 3.12",
        "pytest",
        "tests/unit",
        "tests/integration",
        "--cov=aws_tui",
        "--cov-report=xml",
    )
    _assert_step_has_command(
        workflow,
        "snapshot",
        "pytest (snapshot tier)",
        "uv run",
        "pytest",
        "tests/snapshot",
    )
    _assert_step_has_command(
        workflow,
        "e2e",
        "pytest (e2e tier)",
        "uv run",
        "pytest",
        "tests/e2e",
    )


def test_lowest_dependency_jobs_opt_into_the_duckdb_floor() -> None:
    """Both copies of the lowest-supported-dependencies job run the DuckDB floor test."""
    for workflow_path in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        job = _workflow(workflow_path)["jobs"]["lowest-supported-dependencies"]
        assert job["env"]["AWS_TUI_DUCKDB_FLOOR"] == "1", workflow_path


def test_ci_gates_minimum_supported_dependencies() -> None:
    workflow = _workflow(".github/workflows/ci.yml")
    minimum = workflow["jobs"]["lowest-supported-dependencies"]
    gate_needs = workflow["jobs"]["gate"]["needs"]

    assert minimum["timeout-minutes"] == 20
    assert "lowest-supported-dependencies" in gate_needs
    install = _step(
        workflow,
        "lowest-supported-dependencies",
        "install declared minimum dependencies",
    )["run"]
    exercise = _step(
        workflow,
        "lowest-supported-dependencies",
        "exercise minimum dependency runtime",
    )["run"]
    assert "--resolution lowest-direct" in install
    assert '"moto[server,s3]>=5"' in install
    assert '"pytest-timeout>=2.4"' in install
    assert "tests/minimum_runtime" in exercise
    assert "tests/unit/vm/test_vmx_smoke.py" in exercise


def test_minimum_dependency_jobs_collect_all_runtime_fixtures() -> None:
    """Native decoder fixtures must run alongside dependency-floor smoke tests."""
    for workflow_path in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        exercise = _step(
            _workflow(workflow_path),
            "lowest-supported-dependencies",
            "exercise minimum dependency runtime",
        )["run"]
        arguments = shlex.split(exercise.replace("\\\n", ""))
        assert "tests/minimum_runtime" in arguments, workflow_path


def test_integration_marker_is_reserved_for_s3_compat_tier() -> None:
    marked_files = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests/integration").rglob("*.py")
        if "pytest.mark.integration" in path.read_text(encoding="utf-8")
    }

    assert marked_files == {
        "tests/integration/test_cross_fs_s3_compat.py",
        "tests/integration/test_s3_fs_s3_compat.py",
    }


def test_release_dependency_audit_keeps_locked_hashes() -> None:
    workflow = _workflow(".github/workflows/release.yml")
    _assert_hashed_audit_pair(".github/workflows/release.yml", "audit")
    export_run = _step(workflow, "audit", "export locked requirements")["run"]
    audit_run = _step(workflow, "audit", "pip-audit (locked dependencies)")["run"]
    _assert_supported_python_loop(export_run)
    _assert_supported_python_loop(audit_run)
    assert "requirements-audit-$py.txt" in export_run
    assert "requirements-audit-$py.txt" in audit_run


def test_release_version_and_changelog_are_guarded() -> None:
    workflow = _workflow(".github/workflows/release.yml")
    run = _step(workflow, "verify", "tag-version match")["run"]

    assert "scripts.release_version check-changelog" in run
    # The TestPyPI ``.devN`` rewrite must NOT happen in this step. It runs
    # before every test tier, and ``__version__`` is rendered into the brand
    # banner subtitle, so rewriting it here made the rehearsal lane fail its
    # own snapshot and documentation-contract tiers -- the lane could never
    # reach ``publish-pypi``. See ``stage TestPyPI version``.
    assert "stage-testpypi" not in run


def test_testpypi_version_is_staged_after_every_test_tier() -> None:
    """The ``.devN`` rewrite must sit in ``build``, which waits for every test job.

    ``ui/widgets/brand_banner.py`` renders ``__version__`` into the banner, so
    the demo-mode snapshot goldens embed it and
    ``tests/docs/test_scaffolding.py`` asserts the exact assignment line.
    """
    workflow = _workflow(".github/workflows/release.yml")
    build = workflow["jobs"]["build"]
    names = [str(step.get("name", "")) for step in build["steps"]]

    assert names.index("stage TestPyPI version") < names.index("build wheel + sdist")
    for job in ("edge-versions", "coverage", "s3mock", "snapshot", "e2e", "audit", "docs"):
        assert job in build["needs"], f"build must wait for {job}"
    for job, tier in (
        ("snapshot", "pytest (snapshot tier)"),
        ("e2e", "pytest (e2e tier)"),
        ("docs", "documentation drift and strict build"),
        ("docs", "pytest (documentation contracts)"),
    ):
        _step(workflow, job, tier)

    step = _step(workflow, "build", "stage TestPyPI version")
    assert step["if"] == "needs.verify.outputs.target == 'testpypi'"
    assert "scripts.release_version stage-testpypi" in step["run"]


def test_release_docs_steps_run_with_the_docs_group_installed() -> None:
    """The docs group must be synced before the documentation steps in ``docs``.

    A `uv run --python X` with another interpreter rebuilds `.venv` with the
    default groups only. The audit loop used to do that in the same job, so the
    documentation steps now run in their own job, after a fresh 3.12 docs sync."""
    steps = _workflow(".github/workflows/release.yml")["jobs"]["docs"]["steps"]
    names = [step.get("name") for step in steps]
    docs_index = names.index("documentation drift and strict build")
    resyncs = [
        index
        for index, step in enumerate(steps)
        if "uv sync --locked --python 3.12 --group docs" in step.get("run", "")
    ]
    assert any(index < docs_index for index in resyncs), names


def test_release_pytest_tiers_stay_wired() -> None:
    """Each test tier is its own job under the 60-minute cap, and the gate stays short."""
    workflow = _workflow(".github/workflows/release.yml")
    assert workflow["jobs"]["verify"]["timeout-minutes"] == 15
    for job in ("edge-versions", "coverage", "s3mock", "snapshot", "e2e"):
        assert workflow["jobs"][job]["timeout-minutes"] == 60, job

    _assert_step_has_command(
        workflow,
        "edge-versions",
        "pytest supported Python edge versions",
        "for py",
        "for py in 3.11 3.13; do",
    )
    _assert_step_has_command(
        workflow,
        "edge-versions",
        "pytest supported Python edge versions",
        "uv sync",
        'uv sync --locked --python "$py" --group docs',
    )
    matrix_run = _step(workflow, "edge-versions", "pytest supported Python edge versions")["run"]
    assert "uv sync --locked --python 3.12 --group docs" in matrix_run
    assert 'uv run --python "3.12" pytest' not in matrix_run
    _assert_step_has_command(
        workflow,
        "edge-versions",
        "pytest supported Python edge versions",
        "uv run",
        'uv run --python "$py" pytest tests/unit tests/integration -v',
    )
    _assert_step_has_command(
        workflow,
        "coverage",
        "pytest coverage (unit + in-process integration)",
        "uv run",
        "--python 3.12",
        "pytest",
        "tests/unit",
        "tests/integration",
        "--cov=aws_tui",
        "--cov-report=xml",
    )
    _assert_step_has_command(
        workflow,
        "s3mock",
        "pytest (S3Mock integration tier)",
        "uv run",
        "--python 3.12",
        "pytest",
        "-m integration",
    )
    _assert_step_has_command(
        workflow,
        "snapshot",
        "pytest (snapshot tier)",
        "uv run",
        "--python 3.12",
        "pytest",
        "tests/snapshot",
    )
    _assert_step_has_command(
        workflow,
        "e2e",
        "pytest (e2e tier)",
        "uv run",
        "--python 3.12",
        "pytest",
        "tests/e2e",
    )


def test_no_workflow_requests_the_retired_macos_14_runner() -> None:
    """GitHub retired the macos-14 image on 2026-11-02; a job that asks for it never starts."""
    for workflow_path in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
        text = workflow_path.read_text(encoding="utf-8")
        assert "macos-14" not in text, workflow_path.name


def test_release_smoke_install_covers_supported_python_versions() -> None:
    assert _matrix_values(".github/workflows/release.yml", "smoke-install", "python") == [
        "3.11",
        "3.12",
        "3.13",
    ]


def test_release_runs_behavioral_tests_on_non_linux_platforms_before_publish() -> None:
    workflow = _workflow(".github/workflows/release.yml")

    assert _matrix_values(".github/workflows/release.yml", "platform-tests", "os") == [
        "macos-15",
        "windows-latest",
    ]
    assert workflow["jobs"]["platform-tests"]["needs"] == "verify"
    _assert_step_has_command(
        workflow,
        "platform-tests",
        "pytest platform behavior",
        "uv run",
        "--python 3.12",
        "pytest",
        "tests/unit",
        "tests/integration",
    )
    assert set(workflow["jobs"]["publish-pypi"]["needs"]) == {
        "verify",
        "edge-versions",
        "coverage",
        "s3mock",
        "snapshot",
        "e2e",
        "audit",
        "docs",
        "build",
        "platform-tests",
        "smoke-install",
        "lowest-supported-dependencies",
    }
    assert set(workflow["jobs"]["smoke-install"]["needs"]) == {"verify", "build"}


def test_ci_and_release_run_the_lowest_dependency_job_identically() -> None:
    """The two copies of ``lowest-supported-dependencies`` must not drift.

    They were guarded asymmetrically: the ci.yml assertions required
    ``moto[server,s3]>=5`` and the release.yml ones did not, so when 98ef18ef
    added moto to ci.yml without touching release.yml, nothing noticed. Both
    jobs run the same six test files, and collecting
    ``tests/unit/domain/test_sql_policy.py`` imports
    ``tests/unit/domain/conftest.py``, which imports ``moto.server`` at module
    scope. The release copy therefore exited 4 at collection — and since it only
    runs on a ``v*`` tag, and none has been pushed since v0.7.0, it had never
    executed. Compare the two directly rather than asserting a needle twice.
    """
    ci = _workflow(".github/workflows/ci.yml")
    release = _workflow(".github/workflows/release.yml")

    def _steps(workflow: object) -> tuple[str, str]:
        install = _step(
            workflow, "lowest-supported-dependencies", "install declared minimum dependencies"
        )["run"]
        exercise = _step(
            workflow, "lowest-supported-dependencies", "exercise minimum dependency runtime"
        )["run"]
        return install, exercise

    ci_install, ci_exercise = _steps(ci)
    release_install, release_exercise = _steps(release)

    def _normalise(block: str) -> tuple[str, ...]:
        return tuple(line.strip() for line in block.splitlines() if line.strip())

    assert _normalise(ci_install) == _normalise(release_install), (
        "ci.yml and release.yml install different dependencies for the same job"
    )
    assert _normalise(ci_exercise) == _normalise(release_exercise), (
        "ci.yml and release.yml run different test files for the same job"
    )


def test_release_checks_declared_minimum_s3_dependency_models_before_publish() -> None:
    workflow = _workflow(".github/workflows/release.yml")
    job = workflow["jobs"]["lowest-supported-dependencies"]

    assert job["needs"] == "verify"
    assert job["timeout-minutes"] == 20
    install = _step(
        workflow, "lowest-supported-dependencies", "install declared minimum dependencies"
    )["run"]
    assert "uv pip install --resolution lowest-direct" in install
    assert '--python "$PY" ".[duckdb]"' in install
    assert "aioboto3==" not in install
    assert "botocore==" not in install
    assert '"pytest-timeout>=2.4"' in install
    exercise = _step(
        workflow, "lowest-supported-dependencies", "exercise minimum dependency runtime"
    )["run"]
    assert "tests/unit/infra/test_connection_resolver.py" in exercise
    assert "tests/minimum_runtime" in exercise
    assert "tests/unit/infra/test_keychain.py" in exercise
    assert "tests/unit/test_app_sanity.py" in exercise
    assert "tests/unit/vm/test_vmx_smoke.py" in exercise

    model_check = _step(
        workflow,
        "lowest-supported-dependencies",
        "assert required S3 request model members",
    )["run"]
    assert "import aws_tui" in model_check
    for operation, member in (
        ("CopyObject", "CopySourceIfMatch"),
        ("DeleteObject", "IfMatch"),
        ("DeleteObject", "IfMatchLastModifiedTime"),
        ("DeleteObject", "IfMatchSize"),
    ):
        assert operation in model_check
        assert member in model_check


def test_textual_range_matches_the_audited_compatibility_adapter() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirement = next(
        value for value in project["project"]["dependencies"] if value.startswith("textual")
    )

    assert requirement == "textual==8.2.8"


def test_ci_and_release_require_documentation_contracts() -> None:
    ci = _workflow(".github/workflows/ci.yml")
    release = _workflow(".github/workflows/release.yml")

    assert "docs" in ci["jobs"]["gate"]["needs"]
    _assert_step_has_command(
        ci, "docs", "documentation drift and strict build", "make", "docs-check"
    )
    _assert_step_has_command(
        ci,
        "docs",
        "pytest (documentation contracts)",
        "uv run",
        "pytest",
        "tests/docs",
    )
    _assert_step_has_command(
        release,
        "docs",
        "documentation drift and strict build",
        "make",
        "docs-check",
    )
    _assert_step_has_command(
        release,
        "docs",
        "pytest (documentation contracts)",
        "uv run",
        "pytest",
        "tests/docs",
    )


def test_pages_publication_is_main_only_including_manual_dispatch() -> None:
    workflow = _workflow(".github/workflows/pages.yml")

    assert workflow[True]["workflow_dispatch"] is None
    main_only = "github.ref == 'refs/heads/main'"
    assert workflow["jobs"]["build"]["if"] == main_only
    assert workflow["jobs"]["wiki"]["if"] == main_only
    assert workflow["env"]["UV_VERSION"] == "0.13.4"
    for job_name in ("build", "wiki"):
        setup_uv = next(
            step
            for step in workflow["jobs"][job_name]["steps"]
            if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
        )
        assert setup_uv["with"]["version"] == "${{ env.UV_VERSION }}"
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["deploy"]["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    _assert_step_has_command(
        workflow, "build", "documentation drift and strict build", "make", "docs-check"
    )
    _assert_step_has_command(
        workflow, "build", "documentation contract tests", "uv run", "pytest", "tests/docs"
    )


def test_workflows_reject_stale_lockfiles() -> None:
    for workflow_path in (
        ".github/workflows/ci.yml",
        ".github/workflows/pages.yml",
        ".github/workflows/release.yml",
    ):
        text = (REPO_ROOT / workflow_path).read_text(encoding="utf-8")
        assert "--frozen" not in text, workflow_path
        for line in text.splitlines():
            if "uv sync " in line or "uv export " in line:
                assert "--locked" in line, f"{workflow_path}: {line.strip()}"


def test_package_workflows_reject_denied_artifact_members() -> None:
    for workflow_path, job in (
        (".github/workflows/ci.yml", "pkg"),
        (".github/workflows/release.yml", "build"),
    ):
        workflow = _workflow(workflow_path)
        _assert_step_has_command(
            workflow,
            job,
            "validate artifact contents",
            "uv run",
            "python",
            "-m scripts.check_dist",
            "dist/",
        )


def test_release_smoke_installs_the_source_distribution() -> None:
    workflow = _workflow(".github/workflows/release.yml")
    step = _step(workflow, "smoke-install", "install built sdist and run console entry point")

    assert step["if"] == "matrix.os == 'ubuntu-24.04' && matrix.python == '3.12'"
    assert "dist/*.tar.gz" in step["run"]
    assert "-m aws_tui --version" in step["run"]


def test_wiki_deploy_key_is_validated_before_write() -> None:
    workflow = _workflow(".github/workflows/pages.yml")
    run = _step(workflow, "wiki", "write wiki deploy key")["run"]

    assert 'if [[ -z "${WIKI_DEPLOY_KEY:-}" ]]' in run
    assert "::error::WIKI_DEPLOY_KEY is not configured" in run


def test_homebrew_bump_checks_formula_resources_before_opening_a_pr() -> None:
    """A release that moves a runtime pin must not open a PR with the old resources."""
    workflow = _workflow(".github/workflows/release.yml")
    steps = workflow["jobs"]["bump-homebrew"]["steps"]
    names = [str(step.get("name", "")) for step in steps]

    source = next(step for step in steps if step.get("name") == "checkout the release source")
    assert source["with"]["ref"] == "${{ needs.verify.outputs.tag_sha }}"
    assert source["with"]["persist-credentials"] is False

    export = _step(workflow, "bump-homebrew", "export locked runtime requirements")
    assert export["working-directory"] == "source"
    assert (
        "uv export --locked --no-dev --no-emit-project --no-hashes --no-annotate" in (export["run"])
    )
    assert "--python 3.12" in export["run"]

    check = _step(workflow, "bump-homebrew", "check formula resources against the locked runtime")
    assert "python3 source/scripts/check_homebrew_resources.py" in check["run"]
    assert "--formula tap/Formula/aws-tui.rb" in check["run"]
    assert "--requirements" in check["run"]
    assert (
        names.index("bump formula")
        < names.index("check formula resources against the locked runtime")
        < names.index("open bump PR")
    )


def test_homebrew_checkout_does_not_persist_cross_repo_token() -> None:
    workflow = _workflow(".github/workflows/release.yml")
    checkout = next(
        step
        for step in workflow["jobs"]["bump-homebrew"]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )

    assert checkout["with"]["persist-credentials"] is False


def test_ci_gate_rejects_every_non_success_result() -> None:
    workflow = _workflow(".github/workflows/ci.yml")
    run = _step(workflow, "gate", "require every CI tier")["run"]

    assert '[[ "$result" != "success" ]]' in run


def test_release_creation_does_not_depend_on_runner_gh_cli() -> None:
    release = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")

    assert "gh release create" not in release
    assert "api.github.com/repos" in release


def test_project_and_workflows_require_patched_uv() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"].get("uv", {}).get("required-version") == ">=0.13.4"
    for path in ("ci.yml", "pages.yml", "release.yml"):
        assert _workflow(f".github/workflows/{path}")["env"]["UV_VERSION"] == "0.13.4"


def test_release_workflow_has_no_tag_push_branches() -> None:
    """The release runs only from ``workflow_dispatch``; a ``push`` branch is dead code."""
    workflow = _workflow(".github/workflows/release.yml")
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            run = step.get("run", "")
            assert "event_name" not in run, step.get("name")
            assert "EVENT_NAME" not in run, step.get("name")
            assert "EVENT_NAME" not in step.get("env", {}), step.get("name")


def test_each_gate_runs_the_layer_check_once() -> None:
    """``pre-commit run --all-files`` already runs ``check-layers``; a separate step repeats it."""
    hooks = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hook_ids = {hook["id"] for repo in hooks["repos"] for hook in repo["hooks"]}
    assert "check-layers" in hook_ids
    for workflow_path in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        workflow = _workflow(workflow_path)
        for name, job in workflow["jobs"].items():
            runs = [step.get("run", "") for step in job["steps"]]
            if not any("pre-commit run --all-files" in run for run in runs):
                continue
            assert not any("check-layers.sh" in run for run in runs), (workflow_path, name)
