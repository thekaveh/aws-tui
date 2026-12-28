<!-- opening:start -->

<p align="center">
  <img src="../assets/aws-tui-poster.png" alt="A wireframe cloud of teal light anchored by golden tethers to a glowing point on a dark sea, the AWS-TUI wordmark seated at its luminous core." width="100%">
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

This guide explains installation, source configuration and everyday workflows.
Start with the demo to explore sample resources without AWS credentials.

<img src="../assets/screenshots/aws-tui-running.png" alt="aws-tui showing a Glue Iceberg table and its metadata" width="100%">

## 1. What you can do

- Browse S3 or S3-compatible storage alongside local files; copy, move, rename,
  create folders, delete and preview entries.
- Inspect EMR applications, job runs and logs; submit new Spark jobs, clone existing runs and
  request cancellation of active runs.
- Browse Glue databases, tables, jobs and crawlers, including Iceberg metadata.
- Review and execute allowed read-only SQL in Athena, then inspect results
  and query history.
- Save named navigation workspaces and bookmarks for later application runs.
- Watch selected jobs, queries, crawlers and session transfers in a read-only [scoped overview](cookbook.md#11-watch-selected-jobs-queries-and-transfers).

Glue table and Iceberg snapshot handoffs prefill Athena queries without
executing them. Athena queries can incur AWS charges.
S3 file operations and EMR submit, clone or cancel actions can modify resources.

## 2. Get started

aws-tui supports Python 3.11, 3.12 and 3.13 on macOS, Linux and Windows.
Run from a checkout with `uv`, or install a standalone command from Git.
No aws-tui package is published on PyPI.

1. Follow [Installation](install.md) to choose a checkout or standalone workflow and launch the demo. From a checkout, the demo starts with `uv run aws-tui --demo`.
2. Read [Connections](connections.md) to select your AWS profile or configure an S3-compatible endpoint.
3. Use [Keybindings](keybindings.md) and the [Cookbook](cookbook.md) for navigation and common workflows.

The demo sends no AWS requests, but its local pane uses real files.
Local file operations can modify your filesystem.

## 3. Service guides

| Task | Guide |
| --- | --- |
| Manage files, transfers and recovery | [S3 and local files](services/s3.md) |
| Inspect jobs, logs, cloning and cancellation | [EMR Serverless](services/emr-serverless.md) |
| Inspect tables and Iceberg metadata | [AWS Glue](services/glue.md) |
| Configure query context and inspect results | [Amazon Athena](services/athena.md) |

Glue, Athena and EMR require AWS connections. S3-compatible endpoints support
the file manager only. Transfer recovery starts an explicit new copy;
automatic replay and multipart resume are unsupported.

## 4. Configuration and development

Use [Configuration](configuration.md) for settings and file locations,
[Theming](theming.md) for appearance, and [Platforms](platforms.md) for terminal guidance.

For implementation and extension, read [Architecture](architecture.md) and
[Adding a service](adding-a-service.md). The [Contract ledger](contract-ledger.md)
records the external API and dependency contracts used by the project.

## 5. Get help

Report bugs and request features in the [issue tracker](https://github.com/thekaveh/aws-tui/issues). Report a vulnerability privately, as the
[Security policy](../SECURITY.md) describes, not in a public issue.
