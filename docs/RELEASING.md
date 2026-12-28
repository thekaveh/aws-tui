# Releasing aws-tui

Prepare source, verify the supported platforms, then publish through an authorized channel.

Current release status is in [CHANGELOG.md](../CHANGELOG.md) and [SECURITY.md](../SECURITY.md) (section 1).

GitHub Actions workflows are manual-only. Routine development and promotion
use the applicable local checks in [CONTRIBUTING §5](../CONTRIBUTING.md#5-pull-requests). Pushing a tag does not
publish a release; the hosted publication sequence below requires a separately
authorized manual dispatch. Supported-platform release evidence remains
required; local macOS results alone do not establish it.

```text
edit changelog + version + README
        ↓
open release PR (base develop) · merge
        ↓
open promotion PR develop → main · merge (merge commit, never squash)
        ↓
git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z
        ↓
explicitly dispatch release.yml from vX.Y.Z with target=pypi
        ↓
approve `pypi` environment in GitHub Actions (one click)
        ↓
merge the Homebrew bump PR if one opened (needs `HOMEBREW_TAP_ENABLED=true`; see 4.3–4.4)
```

## 1. Routine release

Prerequisites: uv 0.13.4 or later; GitHub CLI signed in with rights to open and merge
pull requests in `thekaveh/aws-tui`; `uv sync --group docs` run once; on macOS,
`brew install cairo` (`make docs-hero` and `make docs-check` need it). Dispatching
workflows needs the owner's separate authorization (see the introduction above).

Releases are cut on `develop` and reach `main` only through a promotion PR,
the same path every other change takes (see CONTRIBUTING §5). From a clean
`develop`:

```bash
git checkout develop && git pull --ff-only
git checkout -b release/vX.Y.Z

# 1. Cut the changelog: rename [Unreleased] → [X.Y.Z] - <today>
#    and prepend a fresh [Unreleased] block (its intro paragraph stays there).
scripts/cut-changelog.sh X.Y.Z

# 2. Bump the version constant. tests/docs/test_scaffolding.py takes its expected
#    version from the newest dated CHANGELOG.md heading (step 1), so it needs no
#    edit here and is not part of the git add list.
sed -i.bak 's/__version__ = "[^"]*"/__version__ = "X.Y.Z"/' \
    src/aws_tui/version.py && rm src/aws_tui/version.py.bak

# 3. Review installation and release availability in README.md section 3,
#    docs/install.md section 5, and docs/package-readme.md. Update the
#    supported-versions table in SECURITY.md section 1 for the new tag.
#    Keep Git-only guidance until the first package publication is confirmed.
#    Regenerate PYPI.md with make docs-package after changing its source.

# 4. Re-record the snapshot goldens. `__version__` is rendered into the
#    brand banner subtitle (src/aws_tui/ui/widgets/brand_banner.py). Whole-app demo, Athena
#    and first-run goldens embed it. Review every diff for intended version changes.
uv run pytest tests/snapshot --snapshot-update

# 5. Re-render the README/site hero. scripts/docs/render_hero.py rasterizes it
#    FROM one of the goldens re-recorded in step 4, so `make docs-check` fails
#    with "stale generated hero" until this runs and the PNG is committed.
make docs-hero

git add CHANGELOG.md src/aws_tui/version.py README.md SECURITY.md \
        docs/install.md docs/package-readme.md PYPI.md \
        tests/snapshot/__snapshots__ assets/screenshots/aws-tui-running.png
git commit -m "chore(release): cut vX.Y.Z"
git push -u origin release/vX.Y.Z
gh pr create --base develop --title "chore(release): cut vX.Y.Z" --fill
```

Review the PR like any other change and merge it into `develop` after the
applicable local checks pass. Then open the promotion PR from `develop` to `main`:

```bash
gh pr create --base main --head develop \
    --title "chore(release): promote vX.Y.Z to main" --fill
```

Merge the promotion PR with a **merge commit, never squash** and never rebase. `main` must contain `develop`'s exact commits. This keeps the two branches semantically identical and makes the next back-merge a no-op. Verify the final
promotion source locally and record its commit and results in the PR. If
`develop` changes after verification, rerun the affected local checks.

### 1.1. Pre-tag checklist

- **PyPI project status.** Confirm the public project page is reachable and note the latest published version. Before creating a tag, verify that the intended new version is still available on both PyPI and TestPyPI.

- **Clean install smoke.** Remove any old `dist/` first: `uv build` adds to it, and both checks read every artifact there. Build with `uv build --no-build-isolation`, then validate with `uv run python -m scripts.check_dist dist/` and `uv run twine check dist/*`.

    Confirm that both the wheel and sdist contain the complete source module, `py.typed`, and packaged theme payload. Confirm that the sdist retains its build metadata and PyPI readme. Install each artifact into its own fresh temporary
    environment and run `aws-tui --version`, `aws-tui --help`, and
    `python -m aws_tui --version` in both.

- **Supported-platform status.** Obtain passing verification evidence on
    macOS, Linux, and Windows for Python 3.11, 3.12, and 3.13. Record any
    platform-specific exception in the release PR instead of silently relying on
    the Linux result.

- **Release classification.** Glue, Athena, and Iceberg integration are
    minor-version feature work included in the prepared 0.9.0 source.
    For later releases, classify new features as minor-version work and keep
    them in **Unreleased** until the corresponding source cut.
    Match the version constant, dated changelog heading and eventual tag.

- **Demo-mode smoke.** Run `AWS_TUI_DEMO=1 uv run aws-tui` from the release-PR
    branch. Verify that the **DEMO MODE** chip appears in the banner. Verify that the four demo connections (`demo-dev`, `demo-prod`, `demo-shared`, `demo-minio`) cycle through Shift+S. Verify that the S3 pane shows demo objects. Verify that the EMR pane shows two applications plus about 10 job runs across states. Verify that clone-from-detail visibly walks SUBMITTED→SCHEDULED→RUNNING→SUCCESS within about 5 seconds.

- **Interaction-surface smoke.** With at least two demo profiles, start on
    `demo-dev` (`us-east-1`). Use `Tab` / `Shift+Tab` to focus the bordered
    source selector and verify the forward focus ring and reverse focus ring.
    Press `Enter` or `Space` to open it, choose another demo profile such as `demo-shared`
    (`us-west-2`), and press `Enter` to commit.

    Verify the exact connection name
    and region changed as selected: the active source must now read `demo-shared`
    and `us-west-2`. Check Glue `Shift+F` / `Shift+G` filter commands and Athena
    `Shift+W` / `Shift+C` / `Shift+D` selector commands. Open the contextual
    command palette on Glue and Athena and confirm wrong-service commands are
    absent.

    Copy the selected table reference to the typed clipboard. Then insert the copied table reference in Athena under the same source. Refuse a copied reference from another source and confirm the editor, typed clipboard,
    and active profile are unchanged.

- **Clipboard smoke (per OS).** The clipboard port is covered only by unit tests with injected fakes. Nothing in CI ever spawns `pbcopy`, `xclip`, `wl-copy`, `xsel` or `clip.exe`. Thus, delivery itself is unverified by the suite. On each supported OS, copy a path (`P`) and paste it somewhere outside the terminal. Read the toast while doing it. It may say `copied path` only when the paste actually produces that path.

    On a
    terminal with no clipboard helper on `PATH` it must name OSC 52 instead
    of claiming a copy. On **Windows**, this is the only check that exists. Copy a path containing non-ASCII characters, paste it into Notepad, and confirm that the **whole** string arrives. `clip.exe` is fed BOM-prefixed UTF-16LE. A wrong guess there truncates at the first character while still exiting 0.

    On macOS and Linux also confirm a path whose name is not
    valid UTF-8 pastes byte-for-byte.

- **Athena release smoke.** On `demo-dev`, execute `SELECT 1` and
    observe QUEUED/RUNNING/SUCCEEDED lifecycle state. Enter `DELETE FROM events`
    and verify that aws-tui will reject an unsafe statement before dispatch.

    Open Results, page results when a
    continuation is available,
    and verify null/empty rendering.

    Inspect bytes scanned and reuse in the actual Query and History surfaces. Query execution detail and History detail both show bytes scanned and reused-result state. From the successful execution, hand off the exact S3 artifact. Verify S3 opens under the same connection and region at `s3://athena-results/dev/q-dev-succeeded.csv`.

    Confirm named and prepared query detail load and that `demo-prod` is disjoint.
    On `demo-shared`, queries run on the `shared-insights` workgroup, and Run fails
    closed on the DISABLED `shared-retired` workgroup.

- **Glue/Athena/Iceberg release smoke.** On `demo-dev`, open
    `dev_analytics.dev_events_iceberg` in Glue. Inspect the **Snaps**, **Hist**,
    **Mnfst**, **Files**, **Parts** and **Refs** tabs. Select snapshot `4201` and press `Shift+V`. Verify that Athena opens under the same connection and region with `FOR VERSION AS OF 4201 LIMIT 5` in the editor. Verify that no query starts automatically.

    Execute explicitly with `Ctrl+Enter`, compare displayed rows
    with the downloaded CSV, and hand the artifact to S3. Verify **Open query table in
    Glue** returns only for one unambiguous table. Repeat enough of the flow on
    `demo-prod` to prove disjoint content, then confirm that the `demo-shared`
    Glue crawler list shows the scoped access-denied error
    `glue:GetCrawlers denied in demo-shared`.

    Review bytes scanned. Remember that every metadata tab is an Athena query with metadata-query costs. No create/edit/delete operation is in scope.

- **Automated-only Iceberg states.** Stock `demo-dev` does not seed metadata
    continuation, retry, or isolated-tab-failure states, so they are not manual
    smoke requirements. Keep them in automated release verification. `tests/integration/test_demo_mode.py` covers metadata continuation and retry. `tests/unit/vm/glue/test_iceberg_vm.py` covers pagination plus isolated pane failure/recovery. `tests/unit/ui/glue/test_iceberg_view.py` covers the reachable retry button (`↻`) and load-more button (`↓`).

- **Automated-only Athena `Esc` states.** The demo completes a submitted query in about a second, so a hand-timed `Esc` press cannot be repeated reliably. Keep these checks in automated release verification. `tests/unit/vm/athena/test_query_vm.py` covers `Esc` interrupting submission before an execution is available (`test_cancel_command_tracks_every_interruptible_query_phase`) and stopping only the active app-owned execution (`test_explicit_cancel_stops_owned_query_and_marks_cancelled`). `tests/unit/vm/athena/test_history_vm.py` covers the History-only execution that is not cancellable (`test_history_selection_reads_detail_without_granting_stop_authority`). `tests/integration/test_athena_page.py` covers the `Esc` key itself (`test_escape_on_a_focused_closed_selector_stops_the_running_query`).

If any smoke step breaks, fix forward; do **not** tag the release.

The release commit must contain a dated changelog heading for the exact package
version. The workflow rejects `Pending` headings.

The 0.9.0 release notes link the [unpublished 0.8 development history](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/notes/2026-11-12-unpublished-0.8-development-history.md)
and compare `v0.7.0...v0.9.0`. Never add a live Pending 0.8 entry or an invented 0.8
release date.

For future cuts, preserve valid history when curating unpublished staging notes.
Link any historical archive directly from the dated release section.
Review the comparison range to include the entire development period.
`scripts/cut-changelog.sh` preserves the previous Unreleased base; verify it after any editorial consolidation.

Then tag the promotion merge commit on `main` and push the tag:

```bash
git checkout main && git pull --ff-only
git tag -a vX.Y.Z -m "vX.Y.Z"
git push origin vX.Y.Z
```

The tag push does not start `release.yml`. Only after manual publication is
authorized, dispatch it from the matching tag and watch it. GitHub Actions stays
disabled between authorized runs, so enable it first and disable it again after
the run.

Enable Actions in Settings → Actions → General by allowing Actions for
`thekaveh/aws-tui`. `gh api repos/thekaveh/aws-tui/actions/permissions --jq .enabled`
prints `true`.

```bash
gh workflow run release.yml --ref vX.Y.Z -f target=pypi
gh run watch
```

Disable Actions again after the run, whatever its result, in Settings → Actions →
General. The same `gh api` command then prints `false`.

When the `publish-pypi` job hits the **environment approval gate**,
click **Approve** in the Actions UI. This is the final manual stop after all
mandatory release gates have passed.

After approval the pipeline:

1. Publishes only after the `build` job builds and checks the artifacts, which waits for every verify test job (`edge-versions`, `coverage`, `s3mock`, `snapshot`, `e2e`, `audit` and `docs`, each capped at 60 minutes or less), and after the mandatory `platform-tests` gate passes behavioral tests on macOS and Windows. The `smoke-install` gate must also clean-install the built wheel on macOS, Linux, and Windows across Python 3.11, 3.12, and 3.13. The same gate clean-installs the sdist on
   Linux with Python 3.12, covering the artifact consumed by Homebrew.
2. Requires `lowest-supported-dependencies` to install every declared direct
   dependency at its minimum compatible version with `--resolution
   lowest-direct`. It validates the S3 request-model members aws-tui uses. It exercises representative runtime surfaces for Textual/app construction, aioboto3 client creation, LocalFS/AnyIO/aiofiles, SQLGlot, VMx reactive state, and keyring/resolver behavior. It also exercises tomli-w configuration round trips.
3. Exports and audits every locked dependency group for Python 3.11, 3.12, and
   3.13 before publishing to PyPI via Trusted Publisher (sigstore attestation).
4. Creates the GitHub Release with the changelog section as body
   and wheel + sdist attached.
5. Opens a PR in `thekaveh/homebrew-aws-tui` only when the formula has already
   been bootstrapped, `HOMEBREW_TAP_ENABLED=true`, and its resource blocks match
   the locked runtime requirements (`scripts/check_homebrew_resources.py`). Until
   then the entire Homebrew job is skipped; bootstrap the formula manually after
   the first PyPI release. A mismatch fails the job before any PR opens.

Skim the Homebrew PR and merge it when one is created.

## 2. Rehearsing the TestPyPI Pipeline

Use this whenever the release machinery itself changes. This includes a new job, a tweaked artifact layout, or anything that risks burning a real version number.

Enable Actions first, and disable it again after the run, with the routine in section 1:

```bash
gh workflow run release.yml --ref <branch-or-tag-with-workflow-changes> -f target=testpypi
```

This rehearsal uploads both the wheel and source distribution (sdist) to TestPyPI. It requires separate publication authorization and is not a local dry run.
It skips the GitHub Release and Homebrew steps. The workflow rewrites the package
version to `X.Y.Z.dev<run_number>` for this lane so rehearsals are
repeatable despite TestPyPI's immutable versions.

Use `--ref` to point at the branch or tag containing the release-workflow changes you are rehearsing. Otherwise, GitHub runs the workflow from the default branch.
Verify the install end-to-end:

```bash
VERSION="X.Y.Z.dev<RUN_NUMBER>"  # copy from the release workflow's verify output
uv python install 3.13
# --seed installs pip into the environment; a plain `uv venv` has no pip, so a
# bare `pip` would resolve to whatever other interpreter is first on PATH.
uv venv --seed --python 3.13 /tmp/aws-tui-dry
mkdir -p /tmp/aws-tui-dry-artifacts
/tmp/aws-tui-dry/bin/python -m pip download --pre --no-deps \
    -i https://test.pypi.org/simple/ \
    "thekaveh-aws-tui==$VERSION" \
    -d /tmp/aws-tui-dry-artifacts
/tmp/aws-tui-dry/bin/python -m pip install --index-url https://pypi.org/simple/ \
    /tmp/aws-tui-dry-artifacts/aws_tui-"$VERSION"-*.whl
/tmp/aws-tui-dry/bin/aws-tui --version
```

The download step intentionally uses `--no-deps` so only the aws-tui
rehearsal artifact comes from TestPyPI. The install step then resolves
runtime dependencies (boto3, textual, etc.) from real PyPI only. Pinning
the exact `X.Y.Z.dev<N>` version is intentional: once `X.Y.Z` exists on
PyPI, an unpinned install may prefer the final PyPI release over the
TestPyPI rehearsal.

## 3. Rollback

**PyPI does not allow republishing the same version.** Recovery
is always "fix forward, never overwrite":

- **Bad release shipped.** Yank the version on PyPI's web UI
  (Project → Manage → Release → "Yank release"). Yanking hides
  the version from `pip install thekaveh-aws-tui` solver resolutions but
  keeps existing `thekaveh-aws-tui==X.Y.Z` pins working. Then cut a patch
  version (for example, `0.9.1` after `0.9.0`) with the fix.
- **GitHub Release wrong / missing after PyPI succeeded.** Do **not**
  re-run the PyPI publish path for the same version. Create or repair the release manually from the existing tag and checked artifacts. Use `gh release create vX.Y.Z --target <tag-sha> dist/*`, or `gh release upload` for missing assets. Use the matching changelog section as notes.
- **Homebrew bump PR has wrong sha256.** Don't merge it. Close the PR
  and hand-edit the formula against the PyPI sdist sha256 once PyPI is
  serving the final artifact.
- **Smoke install fails on one OS.** The gate catches the problem before the approval step. Fix forward on `develop` and promote to `main` with a merge commit. Before any PyPI approval, move or recreate the tag on the promotion merge commit. Then start a new run from the moved tag:
  `gh workflow run release.yml --ref vX.Y.Z -f target=pypi`. Do not use **Re-run** or **Re-run failed jobs**. A re-run keeps the commit and ref of the first run. Checkout then refuses the moved tag, and **Re-run failed jobs** tests the old wheel again. Do not yank or retag a published version because
  Do not yank or retag a version that has been published.
- **Tag/version mismatch.** The `verify` job fails fast and
  publishes nothing. Fix `version.py`, retag.

## 4. One-time bring-up

These five console steps are not automatable. The maintainer
does them once before the first release through this pipeline.
PyPI/TestPyPI Trusted Publisher and GitHub environments may already
exist; the Homebrew bootstrap waits until the first PyPI artifact is
actually published.

### 4.1. PyPI Trusted Publisher

1. Log into [pypi.org](https://pypi.org) → your account → **Publishing** →
   **Add a new pending publisher**. A pending publisher creates the project on its
   first upload, so the project does not need to exist yet.
2. Fill in:
    - Project name: `thekaveh-aws-tui`
    - Owner: `thekaveh`
    - Repository name: `aws-tui`
    - Workflow name: `release.yml`
    - Environment name: `pypi`
3. Save.

Repeat for [test.pypi.org](https://test.pypi.org) with environment
name `testpypi`.

### 4.2. GitHub Environments

In `thekaveh/aws-tui` → Settings → **Environments** → New
environment:

- `pypi` — add **Required reviewers** = `thekaveh` (you).
- `testpypi` — no protection rules.

### 4.3. Homebrew tap repo

1. Create empty repo `thekaveh/homebrew-aws-tui` on GitHub.
2. After the first PyPI release lands, bootstrap the
   formula manually — see [`docs/homebrew-bootstrap.md`](homebrew-bootstrap.md).
   From the next release onward the `bump-homebrew` job in `release.yml` opens PRs
   automatically, provided the formula's resource blocks match the locked
   runtime requirements. When a release changes a runtime pin, the job fails at
   `check formula resources against the locked runtime` before it opens a PR.
   Then regenerate the changed resource blocks by hand (section 6 of
   [`docs/homebrew-bootstrap.md`](homebrew-bootstrap.md)) and open the tap PR
   yourself.

### 4.4. Homebrew tap token

The `bump-homebrew` job needs to push branches and open PRs
in a DIFFERENT repo than the one running the workflow. The default
`GITHUB_TOKEN` can't cross repo boundaries, so we use a
fine-grained PAT scoped to the tap repo only:

1. github.com → Settings → **Developer settings** → **Personal
   access tokens** → **Fine-grained tokens** → **Generate new**.
2. Resource owner: `thekaveh`. Repository access: **Only select
   repositories** → `homebrew-aws-tui`.
3. Repository permissions:
    - **Contents**: Read and write
    - **Pull requests**: Read and write
4. In `thekaveh/aws-tui` → Settings → **Secrets and variables**
   → **Actions** → **New repository secret** → name
   `HOMEBREW_TAP_TOKEN`, paste the token.

Do not set the `HOMEBREW_TAP_ENABLED` repository variable during this setup.
Until it is `true`, real releases skip the `bump-homebrew` job instead of
failing against an absent or partially configured tap. Enable it only after the
tap repo, formula and token bootstrap is complete
([Homebrew Bootstrap §6](homebrew-bootstrap.md#6-after-bootstrap)).

Token lifespan is the only routine recurring chore — set the
calendar reminder for the expiry date.

### 4.5. Wiki deploy key

`.github/workflows/pages.yml` publishes the generated wiki surface. Its
`wiki` job fails with `::error::WIKI_DEPLOY_KEY is not configured` when the
secret is absent, so the key has to exist before the first documentation
deploy.

1. Generate a dedicated key pair:
   `ssh-keygen -t ed25519 -C "aws-tui wiki deploy" -f "$HOME/.ssh/aws-tui-wiki-deploy" -N ""`.
   The path is outside the checkout, so Git cannot commit the private key.
2. In `thekaveh/aws-tui` → Settings → **Deploy keys** → **Add deploy key**,
   paste `~/.ssh/aws-tui-wiki-deploy.pub` and tick **Allow write access**.
   The wiki lives in the same repository, so one deploy key covers it.
3. In Settings → **Secrets and variables** → **Actions**, add
   `WIKI_DEPLOY_KEY` with the contents of the private
   `~/.ssh/aws-tui-wiki-deploy` file.
4. The hosted wiki job writes the `WIKI_DEPLOY_KEY` secret to a file and
   passes that file to the push. A local
   `python -m scripts.docs.push_wiki --push` run needs `WIKI_DEPLOY_KEY` set to
   the path of the private key file, for example
   `$HOME/.ssh/aws-tui-wiki-deploy`, not its contents. You can also set
   `WIKI_REMOTE`, which defaults to the repository's own `.wiki.git`. `WIKI_KNOWN_HOSTS` is the path of a
   known_hosts file; it defaults to the pinned GitHub host key in
   `scripts/docs/push_wiki.py`.
5. Delete the local key pair once both halves are stored. If you push the
   wiki locally, keep the private key file until that push is done.

Verify without publishing anything: `make docs-wiki` renders the surface and
runs `push_wiki --check`, which performs no network access.

Keep `.aws-tui-wiki-owned.json` in the wiki repository; it records generated
paths and SHA-256 hashes. The first sync claims current generated paths and
preserves unknown files. Later syncs remove retired generated files only when
their bytes match the recorded hash. Empty generated sources or edited retired
files stop synchronization before writes; reconcile them before retrying.
Current generated paths are overwritten. Keep handwritten pages and assets at
separate paths.

## 5. Version policy

Semantic Versioning. Pre-1.0 we're explicit:

- **Patch (`X.Y.(Z+1)`, e.g. `0.8.1`)**: bug fixes only, no API changes, no
  feature additions.
- **Minor (`X.Y+1.0`)**: new features, bug fixes; from 1.0.0 on,
  backward-compatible for users of the canonical `aws-tui` CLI.
- **Major (`X+1.0.0`)**: from 1.0.0 on, breaking changes to the public CLI
  surface (renamed bindings, removed services, renamed config
  keys, etc.).

Before 1.0.0, a breaking change bumps the minor version instead and is listed in
`CHANGELOG.md` with upgrade steps.

The `Development Status` classifier in `pyproject.toml` tracks
the project maturity, not the version number:

- `2 - Pre-Alpha` (v0.0.x – v0.7.0): exploratory.
- `3 - Alpha` (the first tagged release under it is v0.9.0; 0.8 was never tagged, see
  [SECURITY.md](../SECURITY.md)): public release, API may still
  shift in 0.x but breakage is documented in `CHANGELOG.md`.
- `4 - Beta` (when ready): API frozen for 1.0.
- `5 - Production/Stable` (1.0.0): committed SemVer.
