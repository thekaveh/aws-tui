# EMR Serverless

The EMR Serverless service is an AWS-only operational view for applications,
job runs, details, dashboards, and S3 or CloudWatch logs. Browsing and log
inspection are read-only. Reviewed workflows submit a new Spark job, clone
an existing run, or request cancellation of one selected active run.

## 1. Source and application context

The page uses one exact AWS connection and region at a time. The source and
application selectors open as overlays, so expanding a selector does not
resize the run or detail panes. `Shift+S` rebuilds the service under the next
supported AWS source; `Shift+A` selects the next application without opening
the picker.

Source changes close the prior page and stop its pollers before the
replacement page shows data. Selections and cached detail remain scoped to connection,
region, and application identity.

## 2. Runs, details, and logs

The runs pane provides state filters and drives the selected-run detail.
Use Up and Down to move between runs. The selected row stays visible as the
list scrolls, and its details follow the selection. Refresh and additional
pages restore visibility when the selected run remains in the loaded list.

State filters hide or reveal loaded runs without another provider request.
A refresh preserves the selected run's details while that run remains loaded,
even if a filter hides its row. Restoring the filter reveals it again.
Filters do not clear a loading or provider error state.

Compact run lists reserve space for the name or run ID and omit the
timestamp column. Select a run to inspect its full name, ID, state and
timestamp in detail. If the detail request fails, information already
loaded from the runs list remains available with the error.

From the runs pane, press Tab to focus the detail scroll area. Use Up/Down
or `k`/`j` to scroll without changing the selected run. PageUp/PageDown move
by pages; Home/End reach the first and last content. Tab and Shift+Tab
continue through the six page slots in either direction.

Independent pollers refresh applications, runs, and active-run detail, with a
slower cadence when no run is active and terminal-state suppression for
detail. Application discovery requests at most 50 records per page and fails
closed above 100 pages or 1,000 applications. The runs list loads 50 runs per
page. Load more adds pages up to 1,000 runs. At that limit, the last row shows
`Showing first N runs · safety limit` instead of Load more. `r` refreshes the
focused surface.

Applications refresh every 60 seconds. Runs refresh every 60 seconds while a run is
active, or every 6 minutes when none is active. Selected nonterminal run
detail refreshes every 30 seconds. Demo intervals are 30, 30 and 5 seconds,
respectively.

The logs pane loads only on demand. It discovers Spark or Hive log objects
under the selected run's complete prefix. It streams all gzip members in bounded
chunks and applies the configured regular-expression filter. Discovery fails closed if a
provider exceeds 100 listing pages or 200 classified log files, preventing an
unbounded object list from becoming VM state.

Classification uses only the run-relative key suffix. Thus, a configured S3 prefix containing a reserved worker marker cannot change a log's role. Labels use the last retry/worker marker. Retry attempts and worker identity remain visible in the file choices.

The pane
renders retained log lines through a virtualized viewport and updates progress
separately. Long lines scroll horizontally instead of wrapping; rendering does
not discard retained matches. Press `Ctrl+Left` or `Ctrl+Right` to scroll horizontally;
ordinary Left/Right still selects log files or streams.

Displayed lines are limited
to 4,096 characters and marked when clipped. Filtering still uses the full retained lines.

### 2.1. CloudWatch source and loaded data

The logs pane shows separate S3 and CloudWatch destinations for the selected
run. Each source is **configured**, **unavailable**, **unknown**, or **access
denied**. Pending or failed detail reads remain unknown; they do not prove
logging is absent. Enabled CloudWatch is selected when S3 is not configured; when
both are configured S3 remains the default. `Ctrl+S` cycles configured log
sources without changing the AWS connection. There is no automatic failover.

Logging must already be configured on AWS. This read-only example describes a
run's monitoring configuration; aws-tui does not enable or modify it:

```json
{
  "monitoringConfiguration": {
    "cloudWatchLoggingConfiguration": {
      "enabled": true,
      "logGroupName": "/example/emr",
      "logStreamNamePrefix": "example"
    }
  }
}
```

CloudWatch requires `enabled: true`. An omitted group uses
`/aws/emr-serverless`. Default streams start with
`/applications/{applicationId}/jobs/{jobRunId}/`; driver, worker suffixes and
`attempts/{attempt}/` remain distinct choices.

For a custom prefix, discovery
conservatively accepts only names starting with that literal prefix followed
by the same complete application/run path. It first lists the streams under the
prefix followed by this run's `/applications/{applicationId}/jobs/{jobRunId}/`
path, so streams of other runs that share the prefix do not count against the
200-stream limit. Only when that lists nothing does it list the bare prefix, and
it still accepts only this run's path, never another run's streams. Missing
groups/streams show **not created yet** and can be retried. Left/Right selects
an exact stream.

`f` edits the regex filter and `Shift+F` restores its defaults.

Patterns use the `regex` module's VERSION0 syntax, so classes such as `\p{Lu}` are available.
Filters permit at most 64 patterns, with 4,096 characters per pattern. A match
has a shared 50 ms deadline across patterns. CloudWatch matching also has a
100 ms deadline across loaded lines. A limit failure preserves the previous
CloudWatch display and stops follow. Simplify the patterns, reset the filter,
or choose **Show all**.

Matching uses the timeout-capable `regex` engine in VERSION0 mode. Unicode case
folding can differ from Python's standard regex engine, including scoped ASCII
flags. Brace expressions can also use engine-specific syntax, such as fuzzy
matching. Only the `regex` module validates and matches patterns, so a pattern
that Python's standard `re` module rejects can still apply.

Enable
**Match case** when exact character case matters. For CloudWatch,
`filter: loaded data only` means edits immediately reproject retained events
without an AWS request; they are not account-wide searches. Bodies, source
names and regex text render literally, including Rich-style brackets.

### 2.2. Read bounds, follow and credentials

CloudWatch discovery permits 100 pages and 200 returned records, including
rejected/duplicate names. One event read permits 100 pages, 10,000 returned
events, 8 MiB of UTF-8 message bytes, and 1 MiB per event. Each discovery/read
has a 30-second timeout. Continuing beyond a cap or repeating a token fails
closed with fixed guidance.

The pane retains the newest 5,000 whole events /
4 MiB of message bytes, then at most 5,000 display lines / 4 MiB including
newlines. **buffer capped** identifies discarded loaded data. Existing S3
limits remain 100 MiB compressed, 256 MiB decompressed, 1 MiB per line, 5,000 matched lines,
and five cached reads. A read that reaches one of them is marked truncated.

`Ctrl+Alt+L` or the pane's **Start follow** control explicitly starts follow for
CloudWatch. `Ctrl+Alt+L` needs a terminal that reports it; see
[Keyboard shortcuts and terminal input](../platforms.md#11-keyboard-shortcuts-and-terminal-input).
The **Start follow** control works in every terminal. **Stop follow** remains available during a pending read. Follow
waits two seconds after each completed read, with no overlapping polls. Each
poll rereads the last 60 seconds of event time. Every 15th poll also rereads
the last five minutes, for events that CloudWatch stores some time after their
timestamp. If that five-minute read exceeds a read limit, follow skips it and
continues.

Follow deduplicates event IDs and retains separate IDs with identical text. It
stops if it would retain more than 20,000 event IDs from the last five minutes.

An event that CloudWatch stores more than five minutes after its timestamp, or
one inside a skipped five-minute read, may be missed until an explicit reload.
A fixed end bounds eligibility, but pagination does
not provide an atomic AWS snapshot. The status shows Following/Stopped, last
successful check time and latest event time; an empty successful poll advances
the check time. Failures retain the last complete body and stop follow.

Changing application, run, source, stream or monitoring identity immediately
invalidates old read/follow results and requests cancellation. Late results
cannot update the new target; pending requests for the old target are cancelled, and the page waits for them
before it closes or replaces its connection. Credential
recovery restores the exact source/group/stream and filter with one fresh
uncached read. Missing streams or changed monitoring identity reject the
candidate; no default stream is substituted and following stays stopped.

Authentication, denial, throttling and unavailable-service failures have fixed
safe categories; no log body or original exception text enters diagnostics.

The reader needs existing EMR read permissions plus `logs:DescribeLogStreams`
and `logs:FilterLogEvents` on the configured group. It does not require
`logs:GetLogEvents`, `logs:Unmask` or log creation/write permissions. The EMR
job's writer permissions are separate; see
[AWS CloudWatch logging configuration](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/logging.html).

### 2.3. Open or copy a dashboard link

Select a run from a Spark or Hive application. Press `U` (`Shift+U`) for
**Open EMR dashboard**, or `Alt+U` for **Copy EMR dashboard link**.
Both actions open the same review dialog, with the requested action focused.
Help and the command palette show these actions and their configured shortcuts.
On macOS, `Alt+U` needs the Option key to send Meta; see
[Keyboard shortcuts and terminal input](../platforms.md#11-keyboard-shortcuts-and-terminal-input).
The command palette works in every terminal.
They are remappable as `emr.dashboard.open` and `emr.dashboard.copy`.

Review the connection, profile, region, application and run before delivery.
Leave **Attempt** blank for the latest attempt, or enter a positive whole number.
**Access system profile logs** starts off. Enable it explicitly when you need
system profile logs for a Lake Formation-enabled job.

Choose **Open** or **Copy** after review. `Enter` in **Attempt** runs the
action that the dialog opened with. Each accepted action requests a fresh
link for that exact run; repeated actions do not reuse a cached link.
AWS links expire one hour after generation. Request another link after expiry.
The [AWS dashboard API reference](https://docs.aws.amazon.com/emr-serverless/latest/APIReference/API_GetDashboardForJobRun.html)
describes live Spark/Tez interfaces and persistent interfaces for completed jobs.

**Open** sends a browser request. Its acknowledgement does not confirm that the
page loaded or that AWS accepted the link. If browser dispatch is unavailable
or fails, aws-tui requests clipboard delivery of that fresh link.
**Copy** requests clipboard delivery directly. After a clipboard delivery, the
status line of the review shows the outcome: a confirmed native copy, a failed
clipboard helper, or an OSC 52 write that the terminal can ignore.

Close or Escape cancels pending retrieval. Changing source, region, application
or run prevents pending delivery to the old target. Returning to the same run
requires a new review. A browser or clipboard request already admitted for
delivery cannot be recalled. Page teardown waits for owned work.

The AWS identity needs `emr-serverless:GetDashboardForJobRun` permission.
Dashboard access is read-only and is available on protected connections.
Private links are not written to aws-tui logs, history or saved workspaces.
The external browser and clipboard can retain a delivered link.
Demo links are synthetic, and demo mode disables native browser dispatch.

## 3. Submit Spark jobs

Create a blank job for a selected Spark application, or clone a previous Spark
run. Both workflows use the same edit and review controls. They require
`emr-serverless:StartJobRun` and permission to pass the execution role.

### 3.1. Create a new job

Select a Spark application, then press `Shift+N` or choose **New Spark job**
from the command palette. The action is `emr.new_job`; it works without previous
runs or a loaded run detail. Hive and unknown application types cannot open it.

Enter an execution role ARN and entry point. Name, arguments, Spark parameters
and advanced settings are optional. The blank form does not copy any prior run.
Review identifies the connection, profile, region, application, role and effective
request. Application defaults remain inherited and unknown; they are not inferred.

<a id="3-clone-workflow" name="3-clone-workflow"></a>

### 3.2. Clone a run

Press `c` on a selected Spark run to open a prefilled form. Hive, missing or
unsupported job drivers are refused before the Spark form opens. The form
preserves the source name, execution role, entry point, arguments and Spark
parameters. Clone review identifies the source run and compares each preserved
or changed value.

### 3.3. Edit and review

Arguments use a JSON array of strings. Empty strings, embedded newlines,
whitespace and Unicode retain their boundaries. `null` omits the argument field;
`[]` sends an explicit empty array. Spark parameters use a JSON string or `null`.
JSON escapes preserve mixed line endings and Unicode separators exactly.

The advanced JSON object supports `configurationOverrides` (application and
monitoring configuration), `executionTimeoutMinutes`, `retryPolicy`, `mode`,
`executionIamPolicy` and `tags`. Both `BATCH` and `STREAMING` are supported.
Remove a key to omit it. Explicit empty objects and zero timeouts remain
distinct from omission; AWS still enforces release-specific constraints.
Unsupported keys or values are refused with a reason. The installed SDK model
defines supported nested settings.

Choose **Review** before **Submit**, or press Enter in a single-line field.
Application release, network, image and worker settings are inherited from the
current application. For clones, equality with the source application is unknown.
Hidden application defaults are also unknown. Run identifiers, status, timestamps,
attempts and resource usage are read-only outputs; they are not copied.

Scroll through the review. Tab reaches the fixed Back, Cancel and Submit buttons
even at 80×24. Back preserves the form; further edits require a fresh review.
Cancel before submission makes no submit call. A changed source or application
invalidates the form instead of redirecting its request.

### 3.4. Submit and retry

Submit calls the public EMR Serverless `StartJobRun` API. Validation and provider
errors retain the form and show category-specific recovery guidance. Protected
connections explain how to change protection in Settings. Error messages and
diagnostics exclude argument, policy and credential values.

New-job success identifies the returned run and original application. It refreshes
that application's runs and selects the new run when listed. Eventual consistency
or filtering can delay its appearance. A changed current application is not
refreshed or selected by the old request's completion.

Submission carries an app-owned `clientToken`. An unchanged retry after an
ambiguous failure reuses that token. Every request-affecting edit, including
advanced settings, rotates it; reapplying equal values does not. Concurrent Submit
activations cannot start another request.

During submission, **Close** dismisses the form. It does not cancel a job AWS
may have accepted. Successful submission or reopening the form starts a new
intent. Before reopening after an uncertain outcome, inspect the original
application's runs because the earlier request may already have succeeded.

## 4. Cancel selected run

Press `x` (`emr.cancel`), click the **cancel** Commands hint, or choose
**Cancel selected EMR job run** in the command palette. Cancellation is
available for `SUBMITTED`, `PENDING`, `SCHEDULED`, `QUEUED`, and `RUNNING`.
`CANCELLING` and terminal `SUCCESS`, `FAILED`, or `CANCELLED` runs cannot
receive another request. The hint is disabled and the palette entry is removed
when the selected run is ineligible or a request is pending.

If your custom keymap already uses `x` for another action, explicitly remap `emr.cancel` to a distinct unused key. For example, use `z`. See
[Migrating custom x bindings](../keybindings.md#21-migrating-custom-x-bindings)
for the configuration example and the entire-overlay fallback on collision.

The danger confirmation **Cancel EMR job run?** names the exact source
(connection/profile/region), application id, and run id. It starts on
**Keep running**; choose **Request cancellation** to proceed. Escape sends no
request. Changing source, application, or run before acceptance prevents a
request to the old or replacement target. Leaving the page drains its owned
work and confirmation. Results from a superseded target do not notify the new
selection.

The AWS identity needs `emr-serverless:CancelJobRun` permission. The API has
one attempt per deliberate request, with no automatic retry. A denied or
missing target is reported with fixed recovery guidance. After an unconfirmed
network outcome, refresh job state before a deliberate retry: AWS may already
have accepted the earlier request.

An acknowledgement displays **cancellation requested** and leaves cached
state untouched. Existing reads and polling show actual `CANCELLING` (still
active), then `CANCELLED` (terminal); an observed `SUCCESS` or `FAILED` remains
truthful. Key repeats and polls never submit an automatic cancellation.

## 5. Further reading and demo

<a id="5-architecture" name="5-architecture"></a>

<a id="6-verification-and-demo" name="6-verification-and-demo"></a>

The complete keyboard surface is in [Keybindings](../keybindings.md).
Contributors can read the service composition and its tests in
[Adding a New Service](../adding-a-service.md#52-emr-serverless). The
[Consumed Contract Ledger](../contract-ledger.md) records the exact AWS
operations and the pinned SDK model.
For troubleshooting, see [Cookbook §8](../cookbook.md#8-diagnose-local-setup-and-source-access).

Demo mode provides profile-isolated applications, terminal and active runs, and clone transitions. It includes CloudWatch-only and both-source runs with retry/worker streams, and streamable success and failure logs without network access. Demo cancellation changes only the selected backend run to `CANCELLED`,
which existing reads then reveal. A cancelled clone stops its state walk and
cannot resume or affect another run.
