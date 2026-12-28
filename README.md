<!-- opening:start -->

<p align="center">
  <img src="assets/aws-tui-poster.png" alt="A wireframe cloud of teal light anchored by golden tethers to a glowing point on a dark sea, the AWS-TUI wordmark seated at its luminous core." width="100%">
</p>

<h1 align="center">aws-tui</h1>

<p align="center"><strong>A terminal interface for AWS and S3-compatible storage</strong></p>

<p align="center">
  <strong>Runtime and tools:</strong><br>
  <a href="https://www.python.org/"><img alt="Python 3.11, 3.12 and 3.13" src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-3776AB?logo=python&amp;logoColor=white"></a>
  <a href="https://docs.astral.sh/uv/"><img alt="uv" src="https://img.shields.io/badge/uv-installer-DE5FE9"></a>
</p>

<p align="center">
  <strong>Frameworks:</strong><br>
  <a href="https://textual.textualize.io/"><img alt="Textual" src="https://img.shields.io/badge/Textual-TUI%20framework-2F6FED"></a>
  <a href="https://github.com/thekaveh/VMx"><img alt="VMx MVVM framework" src="https://img.shields.io/badge/VMx-MVVM%20framework-5a4fcf"></a>
</p>

<p align="center">
  <strong>AWS services and data:</strong><br>
  <img alt="aioboto3 AWS SDK" src="https://img.shields.io/badge/aioboto3-AWS%20SDK-FF9900?logo=amazonaws&amp;logoColor=white">
  <a href="https://aws.amazon.com/s3/"><img alt="Amazon S3" src="https://img.shields.io/badge/Amazon%20S3-object%20storage-569A31?logo=amazons3&amp;logoColor=white"></a>
  <a href="https://aws.amazon.com/emr/serverless/"><img alt="Amazon EMR Serverless" src="https://img.shields.io/badge/EMR%20Serverless-Spark-FF9900?logo=amazonaws&amp;logoColor=white"></a>
  <a href="https://aws.amazon.com/glue/"><img alt="AWS Glue" src="https://img.shields.io/badge/AWS%20Glue-data%20catalog-8C4FFF?logo=amazonaws&amp;logoColor=white"></a>
  <a href="https://aws.amazon.com/athena/"><img alt="Amazon Athena" src="https://img.shields.io/badge/Amazon%20Athena-SQL-8C4FFF?logo=amazonaws&amp;logoColor=white"></a>
  <a href="https://iceberg.apache.org/"><img alt="Apache Iceberg" src="https://img.shields.io/badge/Apache%20Iceberg-table%20metadata-1F6FB4"></a>
  <a href="https://duckdb.org/"><img alt="DuckDB" src="https://img.shields.io/badge/DuckDB-optional%20Peek-FFF000?logo=duckdb&amp;logoColor=black"></a>
</p>

<p align="center">
  <strong>Status:</strong><br>
  <img alt="Apache-2.0 licensed" src="https://img.shields.io/badge/license-Apache--2.0-3DA639">
</p>

aws-tui brings S3 file management, EMR Serverless, AWS Glue and Amazon Athena
into one keyboard-driven terminal interface. Two independent panes browse S3
or S3-compatible storage beside your local files, so you can copy, move,
rename, delete and preview entries without leaving the keyboard. AWS
connections use your existing profiles, and each S3 pane keeps its own
source. Destructive operations ask for confirmation first.

Inspect EMR Serverless applications, job runs and logs, and browse AWS Glue
databases, tables, jobs, crawlers and Iceberg metadata. The services are
integrated rather than side by side: EMR Serverless, AWS Glue and Amazon
Athena share one active AWS connection, and Athena runs only allowed
read-only SQL. A Glue table or Iceberg snapshot opens in Athena as a
prefilled query that runs only when you choose to execute it.

<!-- opening:end -->

![aws-tui showing a Glue Iceberg table and its metadata](assets/screenshots/aws-tui-running.png)

## 1. Capabilities

- **S3 and local files:** browse two independent panes, copy or move entries,
  rename files, create folders, delete entries and preview file contents.
  Connect to AWS S3 or S3-compatible storage.
- **EMR Serverless:** browse applications and job runs, inspect S3 or CloudWatch
  logs, submit a Spark job, clone an existing run and cancel an active run.
- **Glue and Iceberg:** inspect databases, tables, jobs, crawlers and Iceberg
  metadata. Open a selected table or snapshot in Athena with a starter query.
- **Athena:** choose query context, review and execute allowed read-only SQL,
  browse results and history, and open available result artifacts in S3.
- **Keyboard controls:** navigate with keys, find service actions in the
  command palette, and customize keybindings and themes.
- **Saved navigation:** reopen named workspaces and individual bookmarks across
  application runs.
- **Scoped overview:** watch selected jobs, queries, crawlers and session transfers,
  then open their existing detail views.

Glue catalog, job and crawler inspection is read-only. The Iceberg metadata
tabs, except **Peek**, read through bounded Athena queries, which can incur
charges and write query results. Glue-to-Athena handoffs prefill a
`SELECT * … LIMIT 5` query without executing it. Athena execution can incur
AWS charges and write query results, subject to your AWS permissions and workgroup settings.

S3 file operations can modify objects. EMR submit, clone and cancel
operations modify job state. Destructive operations require confirmation.
See the [service guides](#6-documentation) for each operation's conditions.

## 2. Requirements

- Python 3.11, 3.12 or 3.13.
- Git available on `PATH` for installation from the repository.
- macOS, Linux or Windows with a supported terminal.
- `uv` 0.13.4 or newer for the checkout workflow. Standalone installation uses `uv` or
  optional `pipx`.
- Existing AWS profiles and service permissions for AWS access, or a configured
  S3-compatible endpoint. The demo needs no AWS credentials.

See [platform guidance](docs/platforms.md) for terminal and font recommendations.

## 3. Installation

Currently, no aws-tui package is published on PyPI, so install from the Git repository.
Run the current checkout with `uv`:

```bash
git clone https://github.com/thekaveh/aws-tui.git
cd aws-tui
uv sync --locked
uv run aws-tui --version
```

`uv run` uses the checkout's project environment and current code. Keep using
this workflow when you want to run your local changes.

For a separate `aws-tui` command, the [installation guide](docs/install.md#3-standalone-application-install)
explains `uv tool install` and the optional `pipx` alternative. A standalone
installation uses a separate environment and does not follow your working tree.

The optional DuckDB extra enables Glue Iceberg **Peek**, which reads rows directly
from S3 without Athena. See [optional extras](docs/install.md#2-optional-extras).

## 4. Quickstart

These commands run from the checkout root. For a standalone installation,
replace `uv run aws-tui` with `aws-tui`.

### 4.1. Explore the demo

The demo uses synthetic AWS data and sends no AWS requests. Its local pane
uses your real filesystem; local file operations can modify real files.

```bash
uv run aws-tui --demo
```

The interface opens with sample resources for S3, EMR, Glue and Athena.
A **DEMO MODE** indicator identifies the session.

### 4.2. Open your AWS profile

Configure and authenticate your profile outside aws-tui first. Replace
`analytics` with the name of an existing AWS profile:

```bash
uv run aws-tui --profile analytics
```

The S3 view opens using that profile. Use the service rail or command palette
to open another service. Glue, Athena and EMR require an AWS connection;
S3-compatible connections support the file manager only.

### 4.3. Basic controls

| Key | Action |
| --- | --- |
| `Tab` / `Shift+Tab` | Move focus |
| `:` / `Ctrl+K` | Open the command palette |
| `Shift+S` | Switch the focused pane's source or active service's AWS connection |
| `Space` | Preview a file in the file manager |
| `?` | Open help |
| `q` | Quit |

The bottom Commands pane shows actions available in the current context.
See [keybindings](docs/keybindings.md) for complete controls and custom mappings.

## 5. Configuration and current limits

[Connections](docs/connections.md) explains AWS discovery, S3-compatible setup
and credential recovery. [Configuration](docs/configuration.md) lists file
locations and supported settings.

If access differs from your shell, check the selected source and region.
Use `--profile NAME` for an AWS profile or `--connection NAME` for a configured
connection. These explicit choices override default source selection.

Without those flags, a known `[defaults].connection` takes precedence over
`AWS_DEFAULT_PROFILE` and `AWS_PROFILE`. Changing an environment profile alone
does not override that configured default. If the selected connection fails at
startup, aws-tui opens the next one that works, which can be another account.
An explicit `--profile` or `--connection` never falls back: if that connection
fails, aws-tui exits with an error.
If `config.toml`, `~/.aws/config`
or `~/.aws/credentials` cannot be read, aws-tui opens the connection setup
screen instead of a connection. Use `uv run aws-tui doctor` for local
setup diagnostics. For the steps, see [Cookbook §8](docs/cookbook.md#8-diagnose-local-setup-and-source-access);
for the selection rules, see [connection selection](docs/connections.md#3-auto-discovery-and-sso-cache-probe).

After renewing credentials outside the app, choose **Retry active source credentials**
from the command palette (`:`). This retries the active connection, which after a
startup fallback is the one that opened. It does not repeat queries, jobs or transfers.

**History/Recovery** (`Ctrl+T`) lists saved transfer summaries and interrupted
transfers whose result is unknown. Recovery checks the endpoints again, then
starts a new copy. It does not replay or resume an interrupted transfer automatically.
See [transfer recovery](docs/cookbook.md#4-inspect-transfer-history-and-recovery-after-a-restart) before retrying an interrupted operation.

## 6. Documentation

| Task | Guide |
| --- | --- |
| Install or enable optional extras | [Installation](docs/install.md) |
| Configure sources or recover credentials | [Connections](docs/connections.md) |
| Learn controls and common workflows | [Keybindings](docs/keybindings.md), [Cookbook](docs/cookbook.md) |
| Manage files and transfers | [S3 and local files](docs/services/s3.md) |
| Inspect jobs and logs | [EMR Serverless](docs/services/emr-serverless.md) |
| Inspect tables and Iceberg metadata | [AWS Glue](docs/services/glue.md) |
| Query tables and inspect results | [Amazon Athena](docs/services/athena.md) |
| Adjust settings and appearance | [Configuration](docs/configuration.md), [Theming](docs/theming.md) |

## 7. Contributing, support and license

Read [Contributing](CONTRIBUTING.md) for development setup, architecture and
local verification. Use the [issue tracker](https://github.com/thekaveh/aws-tui/issues)
for bugs and feature requests. [CHANGELOG.md](CHANGELOG.md) records release history.

Report vulnerabilities through the [security policy](SECURITY.md).
Contributors follow the [Code of Conduct](CODE_OF_CONDUCT.md).

aws-tui is licensed under [Apache License 2.0](LICENSE), with attribution in
[NOTICE](NOTICE).
