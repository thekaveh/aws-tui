# Contributing to aws-tui

Thanks for your interest. aws-tui is pre-release; the API and config schema may change before v1.0. Before 1.0.0, a breaking change bumps the minor version and is listed in `CHANGELOG.md` with upgrade steps, as [docs/RELEASING.md](docs/RELEASING.md) section 5 states.

## 1. Quickstart

Install uv 0.13.4 or newer before running checkout commands. The project and
shell entry points reject older versions. This minimum includes the emSign CA
trust-bundle fix; if you use pip separately, use pip 26.2.2 or newer as well.
The locked development environment includes patched pip.

```bash
git clone https://github.com/thekaveh/aws-tui.git
cd aws-tui
./scripts/bootstrap.sh           # uv guard, Python 3.11 hook runtime, sync + hooks
uv run pytest                    # default non-Docker suite
uv run pytest tests/unit         # unit-only fast path
uv run pytest tests/unit tests/integration --cov=aws_tui --cov-report=term-missing
./scripts/dev.sh                 # launch with Textual dev tools (devtools console; restart to pick up .tcss edits)
```

## 2. Layout

This repo follows a strict layer architecture. Each arrow points from a layer to the
layers that it may import; see [docs/architecture.md](docs/architecture.md):

```
View (Textual)   →  ViewModel (VMx), Domain ops, Infrastructure
                    (not aws_session, connection_resolver or composition)
ViewModel (VMx)  →  Domain ops, Infrastructure
Domain ops       →  Infrastructure
Service plugins  →  ViewModel (VMx), Domain ops, Infrastructure
```

`scripts/check-layers.sh` parses imports with `ast`, resolves relative imports, and rejects any forbidden edge.

## 3. Documentation

Documentation is generated, not hand-maintained per surface. `docs/manifest.yaml`
is the single source: it lists every page and the order they appear in. From it,
`scripts/docs/build_docs.py` renders the MkDocs site, the GitHub wiki, `PYPI.md`,
and `mkdocs.yml` itself.

Edit the files under `docs/` and `README.md`. Do **not** hand-edit `mkdocs.yml`, `PYPI.md`, or anything under `generated/`. They are produced from the manifest and overwritten on the next build. Adding a page means adding it to
`docs/manifest.yaml` too, or the completeness check fails.

The docs tooling lives in its own dependency group:

```
uv sync --group docs      # MkDocs Material, cairosvg + fontTools (diagrams), PyYAML
make docs-check           # documentation drift and strict build
make docs-test            # documentation tests, including the cairo raster tests
```

The diagram and hero renders also need the native Cairo library, which `uv sync`
does not install. Install it with `brew install cairo` on macOS or
`sudo apt-get install libcairo2` on Debian/Ubuntu. The Pages workflow installs
it the same way. Without it, `make docs-check` stops with an `OSError` from
cairosvg, and `make docs-test` skips the cairo raster tests instead of running them.

`make docs-check` verifies self-containment (no surface links to another
surface or to GitHub source views) and hierarchical heading numbering. It also
verifies manifest completeness and that the committed generated artifacts match
a fresh render.
Run it locally before submitting documentation changes.

The project opening (the block at the top of the README and of `docs/index.md`,
which also feeds the site landing page and the wiki Home) comes from
`docs/opener.yaml`. Edit that file, run `make docs-opening` to stamp the pages,
and keep the summary at 100–150 words in two paragraphs of 75 words or fewer.
`make docs-check` fails while a page differs from the file.

Run the documentation tests with `make docs-test`. On macOS, `uv run` drops
`DYLD_FALLBACK_LIBRARY_PATH`, so `uv run pytest tests/docs` skips the cairo
raster tests. `make docs-test` sets the library path the same way as
`make docs-check`.

`./scripts/bootstrap.sh` syncs `--all-groups`, so a bootstrapped checkout has
every development dependency group; the optional DuckDB extra for Iceberg Peek needs `uv sync --locked --all-groups --extra duckdb` (bootstrap removes it again), and the docs checks also need Cairo (above). If you sync the `dev` group alone, `uv run pytest` still
collects `tests/docs` — which imports `markdown` and `Pillow` — and those
surface as collection errors rather than skips.

### 3.1. Local verification and publication

Build and verify documentation locally before publication. Keep the generated
site and wiki from the same reviewed source commit:

```bash
make docs-check
make docs-test
```

After publication is authorized, publish the generated wiki through its Git remote.
Review the page and asset diff in a fresh wiki checkout first.

The `scripts.docs.push_wiki` helper records generated paths and SHA-256 hashes in
`.aws-tui-wiki-owned.json`. It preserves unowned files and Git history.
It removes retired generated files only when their bytes match the recorded hashes.
Edited retired files stop synchronization before writes; reconcile them before retrying.
Current generated paths are overwritten. Keep handwritten content at separate paths.
Record the reviewed source and wiki commit IDs with the publication result.

GitHub Pages requires a GitHub-managed deployment workflow, even when the site
was built locally. This repository's workflow is `.github/workflows/pages.yml`.
It runs on a manual dispatch from `main`, deploys the site and pushes the wiki.
Its wiki job needs the deploy key in [docs/RELEASING.md](docs/RELEASING.md) section 4.5.
An Actions-based publishing source cannot accept a local
upload without that deployment. See the
[GitHub Pages publishing-source documentation](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site).
Dispatching `pages.yml` needs Actions enabled first and disabled again afterwards.
Follow the routine in [docs/RELEASING.md](docs/RELEASING.md) section 1.

For local-only builds, an explicitly authorized alternative is branch
publication. Commit the verified `site/` contents and a `.nojekyll` file to a
dedicated `gh-pages` branch. Configure Pages to publish that branch's root.
This still runs GitHub's managed deployment; it does not run project tests.
Obtain authorization for that exception and the publishing-source change first.
Push the reviewed publication branch before selecting it in Pages settings.
Warning: selecting that branch replaces `pages.yml` as the Pages source, so
`pages.yml` no longer deploys the site.

After publication, check the public entry, task links and assets against the
reviewed sources. Record the canonical revision, website address and wiki
revision. A local build does not establish that the public documentation is
current.

## 4. Commits

We use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):

```
<type>(<scope>): <subject>
```

Types: `feat`, `fix`, `chore`, `docs`, `test`, `refactor`, `perf`, `ci`, `build`.
Scopes follow the layer names (`infra`, `domain`, `vm`, `services`, `ui`, `app`, `ci`, etc.).

## 5. Pull requests

- Branch feature, fix, and maintenance work from `develop`. Reserve `main`
  for release-promotion PRs from `develop`. Open the PR early; mark draft
  until ready.
- Dependabot security-update PRs always target `main`, because the
  `target-branch` key in `.github/dependabot.yml` applies only to version
  updates. Close one without merging it, then carry the same dependency change
  to `develop` in a PR from a branch made from `develop`, as for any other
  change. Link the closed PR from the new one.
- Verification runs locally. Run applicable tests, `uv run pre-commit run --all-files`,
  and `make docs-check` before merging. Validate package changes with
  `uv build --no-build-isolation`, `uv run python -m scripts.check_dist dist/`,
  and `uv run twine check dist/*`. Remove an old `dist/` first: `uv build` adds
  to it, and both checks read every artifact there. Record results and platform limitations in
  the PR. Snapshot test changes need explicit review of the goldens diff.
- GitHub Actions workflows are manual-only; pushes, pull requests, and tags do
  not start hosted checks. Do not dispatch workflows during local-only work.
  A macOS result does not establish Linux or Windows compatibility. Requirements
  for evidence from another platform remain open until that evidence exists.
- New services go under `src/aws_tui/services/<name>/` and register in `src/aws_tui/composition.py`. See [docs/adding-a-service.md](docs/adding-a-service.md).
- Adding an AWS API call? Run integration tests against `moto`. For S3-compatible quirks, add a note in [docs/connections.md](docs/connections.md).

<a id="51-windows-unit-reliability" name="51-windows-unit-reliability"></a>

### 5.1. Platform evidence and UI waits

Record the tested revision, OS, Python version, terminal, commands and results
for affected platforms. Mark unavailable native Windows or Linux checks as
unexecuted and state the missing environment. Source review, mocked platform
branches and local proxy environments are separate evidence; none establishes a native pass.
Keep required platform coverage open until the corresponding checks run.

Use bounded waits for observable state rather than fixed sleeps.
A state predicate does not establish rendered geometry or focus.
For coordinate clicks, wait for display, positive geometry and a valid hit target;
assert that Pilot delivered the click. When polling persisted configuration,
retry transient atomic-replacement read failures without treating them as empty configuration.
Keep diagnostics specific to the awaited condition.

The dated Windows investigation is optional maintainer history. It is in the
repository at `docs/superpowers/notes/2026-10-22-windows-investigation-history.md`.
It is not a prerequisite for current contributor tasks.

## 6. Code of conduct

Participation in this project is governed by the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md).
