from pathlib import Path

ROOT = Path(__file__).parents[2]


def _text(path: str) -> str:
    source = (ROOT / path).read_text(encoding="utf-8").replace("\n> ", "\n")
    return " ".join(source.split())


def _current_release_notes() -> str:
    source = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = source.split("\n## [0.9.0] - ", maxsplit=1)[1].split("\n## [", maxsplit=1)[0]
    return " ".join(section.splitlines()[1:]).strip()


def test_current_entry_does_not_describe_shipped_controls_as_deferred() -> None:
    # Runtime details belong in the keybinding guide, not the entry overview.
    text = _text("README.md")
    for stale_claim in (
        "runtime rebinding deferred",
        "runtime wiring is deferred to v0.9 (the `BindingResolver` work",
        "pending `[keybindings]` overlay contract",
        "Streaming Quick Look (deferred)",
        "Command palette (deferred)",
    ):
        assert stale_claim not in text


def test_current_docs_describe_in_session_credential_recovery() -> None:
    keybindings = _text("docs/keybindings.md")
    connections = _text("docs/connections.md")
    s3 = _text("docs/services/s3.md")

    assert "**Retry active source credentials**" in keybindings
    assert "aws-tui never runs the AWS CLI or writes credentials" in connections
    assert "expired SSO, missing credentials, access denied, and network failures" in connections
    assert "preserves each matching pane's current path" in s3
    assert "falls back to remote root only when a saved non-root path no longer exists" in s3


def test_cookbook_describes_live_keybinding_overrides() -> None:
    text = _text("docs/cookbook.md")
    # Check current release prose without including earlier historical claims.
    changelog = _current_release_notes()
    active_docs = f"{text}\n{changelog}"

    assert "Runtime dispatch still uses `AwsTuiApp.BINDINGS`" not in text
    assert "so `d` still follows `AwsTuiApp.BINDINGS`" not in text
    assert "aws-tui reads `[keybindings]` at startup. Restart aws-tui after you edit it." in text
    assert "an empty `[keybindings]` value removes the live keybinding" in text
    # A remap to an editor key steals it from every focused text field.
    assert '"pane.copy" = "o"' in text
    assert '"pane.copy" = "ctrl+y"' not in active_docs
    assert "takes priority over text fields" in text
    assert (
        "If `[keybindings]` names an action that cannot be remapped, aws-tui ignores the whole table."
        in text
    )
    assert '"pane.copy" = "y"' not in active_docs
    assert 'pane.copy = "y"' not in active_docs


def test_connections_uses_the_literal_environment_prefix_contract() -> None:
    text = _text("docs/connections.md")

    assert "`env:PREFIX_`" in text
    assert "`env:PREFIX_*`" not in text
    assert 'credentials = "keychain:minio-local" # or env:PREFIX_' in text


def test_keybindings_describes_shipped_palette_and_runtime_resolver() -> None:
    text = _text("docs/keybindings.md")

    assert "live `AwsTuiApp.BINDINGS`" not in text
    assert "wired directly in `AwsTuiApp.BINDINGS`" not in text
    assert "the palette open binding is deferred" not in text
    assert "Help (`?`) and the command palette (`:` / `Ctrl+K`)" in text
    assert "Use &lt;name&gt; · &lt;region&gt; for &lt;service&gt;" in text
    assert "Dynamic `connection switch <name>` palette entries are not registered" not in text
    assert "All live App-level bindings are installed through `BindingResolver`" in text
    assert "Only actions with registered handlers receive live" in text
    # One bad entry drops the whole overlay, not just that entry.
    assert "aws-tui ignores the entire table" in text
    assert "including the actions that you remapped correctly" in text
    assert "| `app.workspaces` | none (palette only; not remappable) |" in text
    assert '"pane.object_details" = "ctrl+e"' not in text
    assert '"pane.object_details" = "ctrl+l"' in text


def test_keybindings_describes_new_spark_submission_without_a_source_run() -> None:
    text = _text("docs/keybindings.md")

    assert "| New Spark job | `Shift+N` (`N`) |" in text
    assert "| `emr.new_job` | `N` (`shift+n`) | yes |" in text
    assert "including applications with no runs" in text


def test_current_release_notes_do_not_contradict_shipped_handlers_or_demo() -> None:
    release_notes = _current_release_notes()

    assert "(Quick Look, command palette) still need their own handlers" not in release_notes
    assert "seeded in-memory S3 + EMR fakes" not in release_notes
    # Protect the current capability statements, not an old wiring progress log.
    assert "**Structured Quick Look.**" in release_notes
    assert "service actions and dynamic connection/service entries" in release_notes
    assert "Seeded in-memory S3, EMR, Glue and Athena providers" in release_notes


def test_current_docs_do_not_claim_deleted_first_run_or_resume_modals() -> None:
    current = " ".join(
        _text(path)
        for path in (
            "README.md",
            "docs/architecture.md",
            "docs/connections.md",
            "docs/recording-todo.md",
        )
    )
    release_notes = _current_release_notes()

    assert "welcome modal exists" not in current.lower()
    assert "resume modal pops up" not in current.lower()
    assert "FirstRunModal" not in current
    assert "ResumeModal" not in current
    assert "overlays like command palette / confirm / quick look / crash / first-run" not in current
    for path in ("docs/connections.md",):
        text = _text(path)
        assert "**Save and open**" in text
        assert "**Retry discovery**" in text
        assert "No first-run" not in text
        assert "local-only placeholder" not in text
    assert "In-session connection setup (#243)" in release_notes
    assert "Setup leaves AWS config and credentials files unchanged" in release_notes


def test_contributing_documents_gitflow_base_branches() -> None:
    text = _text("CONTRIBUTING.md")

    assert "Branch feature, fix, and maintenance work from `develop`" in text
    assert "Reserve `main` for release-promotion PRs from `develop`" in text


def test_current_keybinding_guide_avoids_platform_and_pr_chronology() -> None:
    keybindings = _text("docs/keybindings.md")

    assert "macOS-tailored" not in keybindings
    assert "PR #" not in keybindings
    assert "post-tag" not in keybindings


def test_release_checklist_covers_published_package_and_platform_status() -> None:
    releasing = _text("docs/RELEASING.md")

    assert "PyPI project status" in releasing
    assert "Clean install smoke" in releasing
    assert "Supported-platform status" in releasing


def test_sso_startup_docs_promise_only_local_no_network_io() -> None:
    surfaces = (_text("README.md"), _text("docs/connections.md"))

    assert "local AWS config and SSO cache reads only; no AWS network call" in surfaces[1]
    for content in surfaces:
        assert "~1 KB" not in content
        assert "Sub-millisecond" not in content
        assert "one `stat`" not in content
        assert "one `os.stat`" not in content


def test_installed_help_and_current_docs_use_executable_contracts() -> None:
    app = _text("src/aws_tui/app.py")
    help_modal = _text("src/aws_tui/ui/widgets/help_modal.py")
    s3 = _text("docs/services/s3.md")
    theming = _text("docs/theming.md")
    recording = _text("docs/recording-todo.md")

    docs_url = "https://thekaveh.github.io/aws-tui/"
    first_run = _text("src/aws_tui/ui/widgets/first_run.py")
    assert "from aws_tui.ui.widgets.first_run import" in app
    assert docs_url in first_run
    assert docs_url in help_modal
    assert "See [b]docs/connections.md[/] in the repo" not in app
    assert '"  docs/connections.md' not in help_modal
    assert "show or hide dotfiles with `.`" not in s3
    # The snippet asks the app for its config folder; a fixed path created
    # ~/.config/aws-tui on macOS, which makes the app switch to that folder.
    assert "from aws_tui.infra.paths import config_home" in theming
    assert '$HOME/.config}/aws-tui/themes"' not in theming
    assert '> "$THEME_DIR/midnight.tcss"' in theming
    assert "The crash dump writer and interactive crash modal are live" not in recording
    assert "The crash dump writer is live" in recording
    assert "is not wired into the unhandled exception path" in recording
    assert "subagent" not in recording.casefold()
    assert "v0.9.0 development docs" in recording
    assert "S3Mock" in recording


def test_current_contract_ledger_discloses_exact_pinned_private_adapters() -> None:
    ledger = _text("docs/contract-ledger.md")

    assert "Textual compatibility adapter uses exact-version private hooks" in ledger
    for private_name in (
        "`_bindings`",
        "`_pre_process`",
        "`_handle_exception`",
        # Textual prints its fatal-error traceback with frame locals and without
        # redaction; the app replaces that exit output.
        "`_fatal_error`",
        "`Screen._clear_tooltip`",
        # The bracketed-paste guard subclasses Textual's private input parser
        # and rebinds the name each driver builds it from; a private surface
        # that the exact 8.2.8 pin is what makes safe.
        "`_xterm_parser.XTermParser`",
        "`Screen._update_auto_focus`",
        "`DataTable._on_idle`",
        # Theme validation reads each loaded widget class's DEFAULT_CSS before
        # it mounts, on a stand-in that carries only ``_node_bases``.
        "`DOMNode._get_default_css`",
        "`DOMNode._css_bases`",
        # The paste guard's default clock is Textual's private parser clock.
        "`textual._time.get_time`",
    ):
        assert private_name in ledger


def test_launch_selectors_document_values_precedence_and_session_contract() -> None:
    # Launch grammar and failure behavior are reference material.
    for path in ("docs/cookbook.md",):
        text = _text(path)
        for flag in ("--connection", "--profile", "--region", "--service", "--location"):
            assert flag in text
        for command in (
            "aws-tui --connection dev --region eu-west-1 --service athena",
            "aws-tui --profile analytics --location 's3://reports-bucket/daily/'",
            "aws-tui --location './downloads'",
        ):
            assert command in text
        for claim in (
            "mutually exclusive",
            "[defaults].connection",
            "AWS_PROFILE",
            "session only",
            "left pane",
            "right pane",
            "local-only",
            "no configuration is saved",
            "one-line",
            "doctor",
            "AWS_TUI_DEMO",
            "emr-serverless",
            "literal",
            "existing native directory",
        ):
            assert claim in text


def test_quick_look_formats_controls_and_budgets_documented() -> None:
    keys = (ROOT / "docs/keybindings.md").read_text()
    cookbook = (ROOT / "docs/cookbook.md").read_text()
    for text in (keys, cookbook):
        for needle in ("CSV", "JSON", "JSONL", "Parquet", "`r`", "64 KiB"):
            assert needle in text
    for needle in (
        "32 physical file requests",
        "8 MiB",
        "512 KiB",
        "32 MiB",
        "50 rows",
        "24 columns",
        "five-second",
        "truncated",
        "Left",
        "Right",
        "Preview timed out",
        "Encrypted Parquet preview is not supported",
    ):
        assert needle in cookbook
    assert "hard native-memory limit" in cookbook
    assert "without another file read" in cookbook


def test_keybindings_guide_lists_every_remappable_action_that_yields_to_text_fields() -> None:
    """The guide's list must follow ``_NON_PRIORITY_ACTIONS``; it missed Shift+Up/Down."""
    import re

    from aws_tui.infra.keymap_store import KeymapStore
    from aws_tui.ui.bindings import _NON_PRIORITY_ACTIONS

    text = _text("docs/keybindings.md")
    marker = "These actions always let a focused text field have their key:"
    sentence = text.split(marker, 1)[1].split("Text fields use", 1)[0]
    listed = set(re.findall(r"`([a-z_]+\.[a-z_]+)`", sentence))
    remappable = {
        action for action in _NON_PRIORITY_ACTIONS if action in KeymapStore.DEFAULT_BINDINGS
    }
    assert listed == remappable


def test_keybindings_guide_gives_no_non_priority_key_as_a_priority_example() -> None:
    text = _text("docs/keybindings.md")
    example = text.split("A key with a modifier, such as", 1)[1].split("takes priority", 1)[0]
    assert "shift+up" not in example
    assert "shift+down" not in example
