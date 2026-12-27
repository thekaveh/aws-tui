# Keybindings

Use the default shortcuts below or customize them in
`<config-dir>/config.toml`. Only actions with registered handlers receive live
bindings.

Letters and named keys work in every terminal. Some shortcuts combine Ctrl or
Alt with Enter, Space, a digit or a second modifier, for example `Ctrl+Enter`,
`Ctrl+Space`, `Ctrl+1`, `Alt+Enter` and `Ctrl+Alt+F`. They need a terminal that reports
them through the kitty keyboard protocol. On macOS, `Alt` shortcuts also need
the Option key to send Meta. See
[Keyboard shortcuts and terminal input](platforms.md#11-keyboard-shortcuts-and-terminal-input).

Every keymap action stays available from the command palette (`:` or `Ctrl+K`). For
SQL, the **SQL** menu and the Run button (`▶`) also work. In the Glue comparison,
`Tab` replaces `Ctrl+1` / `Ctrl+2`.

## 1. Default bindings

### 1.1. Navigation

| Action | Default | Notes |
|---|---|---|
| Cursor up / down | `↑ ↓` or `k j` | vi-style alternatives are first-class |
| Descend into directory / bucket | `Enter` | |
| Ascend one level | `Backspace` or `left` | |
| Switch pane focus | `Tab` / `Shift+Tab` | |

### 1.2. Selection

| Action | Default | Notes |
|---|---|---|
| Enter multi-select mode | `v` | Enters the focused file pane's mode without marking a row |
| Toggle row selection | `Space` | In multi-select, toggles the cursor row; in normal mode, opens Quick Look (CSV/JSON/JSONL/Parquet); `r` toggles cached raw/structured and arrows scroll both axes |
| Toggle mark and move | `Shift+↑` / `Shift+↓` | Toggles the mark on the row the cursor is leaving, then moves. The row it lands on is unchanged, so moving over marked rows unmarks them. On the last row the mark toggles in place. |
| Modifier+click on row | `Shift+Click`, `Ctrl+Click`, `Alt+Click` (`Option` on macOS) | Toggles the mark on the clicked row, but only when the terminal forwards the modifier. Many terminals keep `Shift+Click` for text selection, and terminals never report `Cmd+Click`. `Shift+↑` / `Shift+↓`, or `v` then `Space`, always work. |
| Select all | `a` | Adds marks to filtered real rows in a ready file pane; credential/error contexts retry the active source |
| Clear selection | `u` | Clears all marks, including hidden rows; keeps multi-select mode |
| Exit multi-select mode | `Ctrl+V` | Clears marks and leaves mode; focused editors retain paste |

All five selection commands also appear in the file-manager command palette. They act only on the focused pane and are inert behind modals or during loading. The pane summary uses `multi: N marked · size` to show mode, marked count, and
selected bytes even with zero marks. Hidden marks stay stored but do not participate in transfers or
summary totals until the filter is cleared.

Clear selection removes hidden marks
too. Only keys shared by an alias pair choose behavior from context. Separately
remapped keys and exclusive keys in partly overlapping lists keep each action's
explicit meaning.

### 1.3. File operations

| Action | Default | Notes |
|---|---|---|
| Copy across panes | `c` | Streams through `CrossFsCopy`, shows confirm modal |
| Move across panes | `m` | Review captured entries, both connections and destination; stop on conflict without replacement |
| Delete (with confirm) | `d` | Confirm modal; destructive ops always ask |
| New folder | `n` | Enter a basename, then confirm the focused directory; S3 bucket creation is unsupported |
| Rename in place | `m`, then **Rename** | Available for one marked entry or the cursor row; enter a basename, then confirm |
| Refresh pane | `r` | |
| Copy cursor entry path | `p` | Copies the full path of the entry under the cursor. Also listed in the command palette as **Copy cursor entry path**. |
| Copy pane path | `P` (`shift+p`) | Copies the pane's current directory path; the pane's top border is also a click target. Also listed in the command palette as **Copy pane path**. |

### 1.4. Overlays

| Action | Default | Notes |
|---|---|---|
| Transfer history and recovery | `Ctrl+T` | `app.transfer_history`; also available from the Transfers overlay and palette, including empty history |
| Focus active transfers | Unbound | Choose **Focus active transfers** from the command palette; use Tab/Shift+Tab to choose a control, Enter/Space to activate, and Escape to return to the service. |
| S3 object details | `Ctrl+O` | Read-only current S3 object properties; Copy / Ctrl+C copies the full selected field |
| Quick Look | `Space` | In normal file-pane mode, previews CSV/JSON/JSONL tables and Parquet schema/sample; `r` toggles the cached raw 64 KiB prefix, `Up`/`Down` and `Left`/`Right` scroll, and `Esc`/`Space` close; multi-select toggles its mark |
| Fuzzy find | `Ctrl+P` | Find and select a loaded entry |
| Filter pane | `/` | Edit the loaded name filter live |
| Command palette | `:` / `Ctrl+K` | Opens the fuzzy app-command palette |
| Workspaces and bookmarks | `:` / `Ctrl+K`, then **Workspaces and bookmarks** | `app.workspaces` is palette only and cannot have a key ([§3](#3-action-ids)). Up/Down move the list highlight, also from the name field; Tab selects Save/Open/Rename/Delete, Enter applies, Esc closes |
| Scoped overview | `:` / `Ctrl+K`, then **Scoped overview** | `app.overview` is palette only and cannot have a key ([§3](#3-action-ids)). Watch selected jobs, queries, crawlers and session transfers; refresh manually and open an existing detail view |
| Theme picker (modal) | `t` | |
| Cycle to next theme (no modal) | `Shift+T` (`T`) | |
| Help overlay | `?` | |

### 1.5. Pane chrome

| Action | Default | Notes |
|---|---|---|
| Open Settings | `,` (comma) | Opens the in-app Settings nav page directly. Equivalent to arrow-keying down to the Settings row in the rail and pressing `Enter`. |
| Switch source | `Shift+S` (`S`) | On S3, cycles the focused pane through `local` and resolver-ordered configured sources. On single-context AWS services such as EMR, Glue, and Athena, rebuilds the current service under the next supported AWS profile. |

The service rail is always visible. Settings appears at its bottom.
`m` opens the file-manager move and rename review (§1.3).

### 1.6. Connection and Authentication

| Action | Default | Notes |
|---|---|---|
| Retry active source credentials | `a` | Re-probes the active source in file-pane credential/error contexts and Glue/Athena pages. A ready file pane selects all visible entries. EMR uses `a` for its application picker; use **Retry active source credentials** in the palette there. |
| Exact configured source | `:` / `Ctrl+K`, then **Use &lt;name&gt; · &lt;region&gt; for &lt;service&gt;** | Search by connection name or region. On S3, changes the focused pane; on Athena, Glue and EMR Serverless, changes the page's source. |

Help (`?`) and the command palette (`:` / `Ctrl+K`) show the same command
names and configured shortcuts. Help groups Global and active-service commands;
palette rows mark their scope. Commands unavailable in the current context are
omitted. `Unbound` means a command has no configured keyboard shortcut.

Search **Go to Athena**, **Go to Glue**, **Go to EMR Serverless**, **Go to S3**,
or **Settings** to change pages. Service choices follow the active connection's
supported services; S3-compatible connections offer S3 and Settings.

Exact-source commands use locally configured or resolved connection/region
tuples. Source names and regions display literally, including punctuation;
terminal control characters appear as visible escape notation. An empty region
displays `(default region)`. S3 source choices require a focused pane; Settings
has no source choices. No remote resource search or additional regions are
fetched when Help or the palette opens. **Switch source** and `Shift+S` retain
their existing source-cycle behavior.

### 1.7. App

| Action | Default | Notes |
|---|---|---|
| Cancel / dismiss modal | `Esc` | Modal-owned; works on every modal that ships in v0.9.x |
| Quit | `q` or `Ctrl+C`; also `Ctrl+Q` | `Ctrl+Q` is Textual's built-in quit. It is not an action ID, cannot be remapped, and works while a text field has focus. An overlay that binds `Ctrl+Q` is refused with an invalid-keybinding warning, and the whole `[keybindings]` table then falls back to the defaults. All three run the same graceful shutdown. In an editable text field on the base screen, `Ctrl+C` with nothing selected does not quit; it shows a hint to leave the field and press `q` ([§2](#2-customizing) explains the text-field rule). |

### 1.8. EMR Serverless

These actions are wired by `EmrServerlessPage`. The EMR page is mounted in
place of the S3 dual-pane when the **EMR** navigation row is selected.
While it is shown, its bindings take precedence over the file-pane bindings.
Non-printable navigation keys use App priority where appropriate; printable
action keys remain non-priority so a focused editable widget can consume text
first.

| Action | Default | Notes |
|---|---|---|
| Open application picker | `a` | Opens the applications dropdown above the LEFT pane. The picker overlays the current layout without resizing the runs or detail panes. It is also reachable with `Tab` and opens with `Enter` or `Space`. |
| Select AWS source | `Tab`, then `Enter` / `Space` | The bordered source selector chooses an exact configured profile and region; `Shift+S` remains the resolver-order shortcut. |
| Cycle next application | `Shift+A` | Cycles to the next EMR application without opening the picker. `Shift+S` remains available to switch the EMR page to the next configured AWS profile. |
| State filter chips | `1` `2` `3` `4` `5` | Multi-select toggles, one chip per state in this key order: `SUCCESS` / `RUNNING` / `PENDING` / `FAILED` / `CANCELLED`. The transient pre-terminal states `SUBMITTED` / `SCHEDULED` / `QUEUED` / `CANCELLING` are NOT chip-filterable — they always render (they're members of the initial all-on default filter set and have no toggle key). |
| Cursor up / down | `↑` `↓` (also `k` / `j`) | Moves the LEFT-pane row cursor; master-detail follows the cursor (the RIGHT pane re-loads on every cursor move, not only on `Enter`). |
| Scroll run details | `↑` / `↓`, `k` / `j`, `PageUp` / `PageDown`, `Home` / `End` | Focus detail with `Tab` from runs. Scroll lines, pages, or to the content boundaries without changing the selected run. |
| Load more runs | `PageDown` | With the runs list focused, loads the next page of runs when one is available. Clicking the **Load more (PgDn)** row at the end of the list does the same. Disabled at the list end or 1,000-run cap; at the cap, the last row shows **safety limit**. |
| Select run (explicit) | `Enter` | Re-emits `RunSelected` for the cursor row. |
| Refresh | `r` | Forces an immediate poll of the focused surface. On the application picker or source selector, it re-reads the application list. On the detail pane, it reloads the selected run's detail. Anywhere else (runs list, navigation rail), it re-reads the runs. With logs focused, `r` is **Reload logs**. |
| Open EMR dashboard | `U` (`Shift+U`) | `emr.dashboard.open`: review the selected Spark/Hive run and options, then choose Open or Copy. |
| Copy EMR dashboard link | `Alt+U` | `emr.dashboard.copy`: open the same review with Copy focused; fetch a fresh link after acceptance. |
| New Spark job | `Shift+N` (`N`) | `emr.new_job`: open a blank edit/review form for the selected Spark application, including applications with no runs |
| Cancel selected job run | `x` | `emr.cancel`: danger confirmation names the exact source, application and run; starts on Keep running. Request cancellation is available only for SUBMITTED, PENDING, SCHEDULED, QUEUED and RUNNING, while idle. Requires `emr-serverless:CancelJobRun`. Acknowledgement leaves cached state untouched; existing polling observes CANCELLING/CANCELLED. The Commands hint and palette use the same action. |
| Clone selected job run | `c` | Opens the Spark clone form from the focused run. Edit arguments, Spark parameters and advanced settings as JSON, choose Review, inspect source identity and changes, then Submit. Enter in a single-line field opens review; Tab reaches the fixed footer. Unsupported drivers are refused. Escape closes the form; it does not cancel an AWS job already submitted. |
| Cycle pane focus | `Tab` / `Shift+Tab` | 6-slot cycle: nav rail → source selector → application selector → runs pane → detail pane → logs pane → nav rail. |
| Backspace | `Backspace` | No-op on EMR (symmetric to `Descend` having an EMR branch). |
| Load logs (on-demand) | `Enter` | Loads the selected S3/CloudWatch source into the RIGHT-logs pane (first press in the logs slot after Tab-focusing). File chips preserve exact retry attempt and Spark executor or Hive/Tez worker identity, including rotated stdout/stderr objects. |
| Scroll log lines horizontally | `Ctrl+Left` / `Ctrl+Right` | With logs focused, view long lines without wrapping. Left/Right continues to select files or streams. |
| Reload logs | `r` | Re-fetches the exact selected log source/stream, even on an S3 cache hit. |
| Cycle log destination | `Ctrl+S` | `emr.logs.source`: cycles configured S3/CloudWatch destinations with logs focus. |
| Start/stop CloudWatch follow | `Ctrl+Alt+L` | `emr.logs.follow`: explicit follow; stop works during pending reads. |
| Open log filter modal | `f` | Edit regex patterns, toggle "Show all" or "Match case"; ``Apply`` re-fetches S3; CloudWatch filters retained loaded data without a request. |
| Reset log filter | `Shift+F` | Clears the logs filter and returns to the default log view. |
| Scroll log lines up / down | `↑` `↓` (also `k` / `j`) | Navigate the loaded log line view (when RIGHT-logs pane is focused). |

Both dashboard actions appear in Help and the command palette with their resolved
shortcuts. `Alt+U` and `Ctrl+Alt+L` need terminal support; see
[Keyboard shortcuts and terminal input](platforms.md#11-keyboard-shortcuts-and-terminal-input).
In every terminal, the command palette gives both dashboard actions, and the
logs pane's **Start follow** control starts follow. See [dashboard review and delivery](services/emr-serverless.md#23-open-or-copy-a-dashboard-link)
for attempts, system profile logs, expiry, permissions and clipboard outcomes.

> **Right-pane refresh note:** `r` refreshes the currently focused
> right-side surface: detail focus reloads the selected job-run detail;
> logs focus re-fetches the selected S3/CloudWatch log source.

### 1.9. AWS Glue

Glue is a single-context AWS service. It keeps one active connection
and region for the whole page; S3-compatible connections are excluded. The
bordered **AWS source** selector stands on its own. Jobs and Crawlers add an
adjacent bordered state selector without an enclosing context frame.

The untitled segmented view frame is one Tab stop. Its active view keeps accent text after focus moves into content. The active view gains a soft fill while the frame is focused. Focus a selector and press `Enter` or `Space` to open it. Use the arrow keys and `Enter` to commit a value. Press `Esc` to close it without changing the value.

Every selector dropdown overlays the current layout; opening or
closing it leaves the context row, view tabs, and adjacent content panes at the
same size.

| Action | Default | Notes |
|---|---|---|
| Catalog / Jobs / Crawlers | `1` / `2` / `3` | Selects the corresponding Glue view. |
| Choose job-run state | `Shift+F` (`F`) | Runs `glue.choose_run_state`, focuses and opens the bordered **Run state** selector in Jobs. |
| Choose crawler state | `Shift+G` (`G`) | Runs `glue.choose_crawler_state`, focuses and opens the bordered **Crawler state** selector in Crawlers. |
| Cursor up / down | `↑` `↓` (also `k` / `j`) | Moves the focused resource list or scrolls detail. |
| Cycle focus | `Tab` / `Shift+Tab` | Walks the complete deterministic Glue ring described below; reverse traversal is the exact inverse. |
| Refresh active view | `r` | Reloads only the selected Catalog, Jobs, or Crawlers view. |
| Load more rows in the focused list | `l`, or `:` / `Ctrl+K`, then **Load more Glue rows** | Loads the next focused resource or Iceberg metadata page; clicking `more available` does the same. Disabled at the list end or 1,000-item cap. **Peek** instead runs a new DuckDB query at each limit step: 100 → 1,000 → 10,000. See [paging and Peek limits](services/glue.md#3-iceberg-metadata). |
| Switch AWS source | `Shift+S` | Runs `app.swap_source` and rebuilds Glue under the next resolver-ordered supported AWS profile and region. The bordered **Source** selector can instead choose an exact source. |
| Compare table definitions | `Ctrl+G` | Runs `glue.compare_tables`. Opens independent Left/Right source, region and table selection; no counterpart is selected automatically. See the [comparison workflow](services/glue.md#5-compare-table-definitions) for modal keys, refresh and full-summary copy. |
| Copy selected table reference | `y` | Runs `glue.copy_table_ref`. The canonical, fully quoted identifier and its source identity are retained in the authoritative typed in-app clipboard. The OS clipboard write then goes through the single app-level writer. Its toast names the channel that actually accepted the text and never reports an unacknowledged OSC 52 write as a copy. |
| Open selected table location in S3 | `:` / `Ctrl+K`, then **Open table location in S3** | `glue.open_s3_location` is palette-only and absent from `KeymapStore.DEFAULT_BINDINGS`. It preserves the exact Glue connection name and region; malformed or missing locations do not navigate. |
| Query selected table in Athena | `Shift+Q` (`Q`) or `:` / `Ctrl+K`, then **Query table in Athena** | Runs `glue.query_in_athena` for a visible selected Glue table. It opens Athena, resolves the exact catalog/database request context, and prefills the quoted `SELECT * FROM "database"."table" LIMIT 5`; it does not execute the query. |
| Query selected Iceberg snapshot in Athena | `Shift+V` (`V`), `:` / `Ctrl+K`, then **Query Iceberg snapshot in Athena**, or the Iceberg time-travel button | Runs `glue.time_travel_in_athena` only for a visible selected snapshot on the **Snaps** (snapshots) tab. It opens Athena with the same exact source and bounded SQL plus `FOR VERSION AS OF <snapshot-id>` before `LIMIT 5`; it does not execute the query. |
| Explain Iceberg metadata or compare snapshots | **Info**, or `:` / `Ctrl+K`, then **Explain Iceberg metadata or compare snapshots** | Uses loaded metadata. See [snapshot comparison and current observations](services/glue.md#31-explain-metadata-and-compare-snapshots) for selection, units and limits. |

`Ctrl+G` is reserved by `glue.compare_tables` in the default keymap. If an existing configuration assigns it to another action, explicitly disable `"glue.compare_tables" = []` or remap that action. For example, remap it to `"alt+g"` in `[keybindings]`. Otherwise the existing collision validator rejects the overlay. The comparison remains available in the command palette when unbound.

Glue's forward focus order is:

- **Catalog:** Source, view tabs, databases, tables, table detail, then every
    visible and enabled Iceberg tab/control, and the navigation rail.

    The seventh Iceberg tab, **Peek**, previews table rows through a local DuckDB engine. It needs the optional `duckdb` extra and an AWS profile connection. It is absent without an AWS profile connection, following the same Iceberg-only visibility gating as the six metadata tabs. When the extra is missing, the tab stays present and selectable — never disabled. Choosing it is how the install prompt is reached.

- **Jobs:** Source, Run state, view tabs, jobs, runs, job detail, and the
    navigation rail.

- **Crawlers:** Source, Crawler state, view tabs, crawlers, crawler detail, and
    the navigation rail.

Disabled Iceberg Info/load-more/retry/time-travel controls are omitted. `Shift+Tab`
walks the same active ring in reverse.

### 1.10. Amazon Athena

Athena is a single-context AWS service; its controls do not appear for
S3-compatible connections. Source, Workgroup, Catalog, and Database are four
individually framed selectors in one unframed row. Focus one and press `Enter`
or `Space` to open it. Each option list overlays the current layout; opening or
closing a picker does not resize the selector row, view tabs, or query surface.

The untitled segmented view frame uses the same persistent active accent text,
focused soft fill, and single keyboard focus stop as Glue.

| Action | Default | Notes |
|---|---|---|
| Query / History / Results / Saved | `1` / `2` / `3` / `4` | Selects the matching Athena view. |
| Choose workgroup / catalog / database | `Shift+W` / `Shift+C` / `Shift+D` | Runs `athena.choose_workgroup`, `athena.choose_catalog`, or `athena.choose_database` and opens the corresponding selector. |
| Execute editor SQL | `Ctrl+Enter` | Runs `athena.execute` only after the local read-only SQL validation succeeds. |
| Stop query | `Esc` | Runs `athena.cancel`; Stop interrupts query submission or stops the active app-owned execution. |
| SQL authoring menu | `Alt+E` | `athena.sql_authoring`; completion, formatting, local files, and local snippets. |
| Complete at cursor | `Ctrl+Space` | `athena.complete`; inserts the selected current-context suggestion. |
| Format SQL layout | `Ctrl+Alt+F` | `athena.format_sql`; an explicit, undoable layout edit. |
| Open local SQL file | `Ctrl+Alt+O` | `athena.open_sql`; bounded UTF-8 `.sql` load with modified-document confirmation. |
| Save SQL file | `Ctrl+Alt+S` | `athena.save_sql`; saves the current path or asks for one. |
| Save SQL file as | `Ctrl+Alt+Shift+S` | `athena.save_sql_as`; chooses a path and confirms overwrites. |
| Insert / save local snippet | SQL menu or command palette | `athena.insert_snippet` / `athena.save_snippet`; remappable, with no default key. |
| Load more | `l` | Runs `athena.load_more`: loads the next page of the focused list (workgroups, catalogs, databases, tables, history or saved queries) or of the selected result. |
| Inspect selected cell | `Alt+Enter` | `athena.inspect_cell`; complete read-only value; Escape/Close restores the cell. |
| Copy selected cell / row as JSON | `Alt+C` / `Alt+Shift+C` | `athena.copy_cell` / `athena.copy_row`; original values, null and empty distinguished. |
| Filter loaded results | `Alt+F` | `athena.filter_results`; literal case-insensitive substring; Apply, Clear, Cancel. |
| Sort selected column | `Alt+S` | `athena.sort_results`; ascending → descending → loaded order; lexical strings, null last. |
| Reset local result controls | `Alt+R` | `athena.reset_results`; clears filter and sort. |
| Export result rows to a local file | `Alt+X` | `athena.export_results`; review loaded-view or complete-execution CSV/JSON, or the original AWS CSV artifact. |
| Switch AWS source | `Shift+S` | Runs `app.swap_source` and rebuilds Athena under the next resolver-ordered supported AWS profile and region. The bordered **Source** selector can instead choose an exact source. |
| Insert copied table reference | `i` | Runs `athena.insert_table_ref`, selecting Query when needed and inserting at the editor cursor or replacing its active selection. It refuses a copied connection/region that differs from Athena's active source and leaves both editor and typed clipboard unchanged. It never switches profiles because that could discard unrelated editor state. |
| Open result artifact in S3 | `:` / `Ctrl+K`, then **Open Athena result in S3** | `athena.open_result_location` is palette-only and absent from `KeymapStore.DEFAULT_BINDINGS`. It is available only on Results with a loaded execution, or on History with a succeeded selection. It validates the successful execution's exact connection, region, and S3 URI before navigating. |
| Open query table in Glue | `:` / `Ctrl+K`, then **Open query table in Glue** | `athena.open_in_glue` is palette-only and works only when the current read-only SQL resolves to one visible table. |

Athena's forward focus order starts with Source, Workgroup, its enabled load-more button, Catalog, and its enabled load-more button.
Database and its enabled load-more button follow.
On Query, available Table and load-more controls precede the view tabs.
The active view's controls and navigation rail follow the tabs. The
Query view lays out Query controls above the Query editor, then Execution
detail. The active-view controls are:

- **Query:** editor, enabled Run button (`▶`), enabled stop button (`■`), enabled Drafts, enabled SQL, enabled Reuse, query status, execution detail.
- **History:** history list, enabled load-more button (`↓`), enabled open-results button (`↗`), history detail.
- **Results:** results table, enabled load-more button (`↓`), enabled Export.
- **Saved:** named queries, enabled named-query load-more button (`↓`), prepared statements,
  enabled prepared-statement load-more button (`↓`), saved-query detail, enabled open-in-editor
  button (`↗`).

Unavailable buttons are omitted, and `Shift+Tab` is the exact reverse order.
Result actions appear with configured keys in Help and the Athena
command palette. See [loaded result semantics](services/athena.md#5-inspect-and-control-loaded-results)
for JSON encoding, paging scope, reset behavior, and clipboard limitations.

SQL authoring actions also appear in Help and the command palette with configured keys.
`Ctrl+Enter`, `Ctrl+Space`, `Alt+Enter`, the `Ctrl+Alt` shortcuts and, on
macOS, the `Alt` shortcuts need terminal support; see
[Keyboard shortcuts and terminal input](platforms.md#11-keyboard-shortcuts-and-terminal-input).
If your terminal does not report a shortcut, use the **SQL** menu, the Run
button (`▶`) or the command palette.
See [SQL authoring](services/athena.md#2-author-sql-and-use-local-files) for file, completion, snippet, and undo behavior.

Bare printable bindings, including `i`, `W`, `C`, and `D`, are deliberately
non-priority: a focused Athena editor receives them as text. Use the command
palette or move focus outside the editor to invoke those actions.

## 2. Customizing

A binding can be a single keystroke or a list of fallback keystrokes:

```toml
[keybindings]
"pane.copy" = "c"
"pane.delete" = "d"
"app.command_palette" = ["ctrl+k", ":"]
"app.help" = "?"
"app.themes" = "t"
"app.cycle_theme" = "T"
"app.swap_source" = "S"
"emr.next_application" = "A"
"emr.new_job" = "N"
"emr.dashboard.open" = "U"
"emr.dashboard.copy" = "alt+u"
"emr.cancel" = "x"
"glue.catalog" = "1"
"glue.jobs" = "2"
"glue.crawlers" = "3"
"glue.choose_run_state" = "F"
"glue.choose_crawler_state" = "G"
"glue.compare_tables" = "ctrl+g"
"glue.copy_table_ref" = "y"
"glue.query_in_athena" = "Q"
"glue.time_travel_in_athena" = "V"
"athena.query" = "1"
"athena.history" = "2"
"athena.results" = "3"
"athena.saved" = "4"
"athena.choose_workgroup" = "W"
"athena.choose_catalog" = "C"
"athena.choose_database" = "D"
"athena.insert_table_ref" = "i"
"athena.execute" = "ctrl+enter"
"athena.cancel" = "escape"
"athena.load_more" = "l"
"athena.inspect_cell" = "alt+enter"
"athena.copy_cell" = "alt+c"
"athena.copy_row" = "alt+shift+c"
"athena.filter_results" = "alt+f"
"athena.sort_results" = "alt+s"
"athena.reset_results" = "alt+r"
```

The default map is declared in `infra/keymap_store.py`. aws-tui checks the
whole `[keybindings]` table at startup. If one entry names an unknown action,
assigns a malformed key, or gives two actions the same key (§2.1), aws-tui
ignores the entire table. Every action then uses its default key, including the
actions that you remapped correctly. aws-tui writes a warning to its log and
starts normally. A value that is not a string or a list of strings, for example
`false` or `1`, is different: aws-tui refuses the whole `config.toml` until you
repair it.

Run `aws-tui doctor` to check the table. Its `keymap` line reads `ok`, or it
names the problem: `unknown_action`, `keybinding_collision` or
`invalid_keybinding`. The actions marked `not remappable` in
[§3](#3-action-ids) cannot have a key. An entry for one of them counts as an
unknown action.

A key with a modifier, such as `ctrl+l` or `alt+d`, takes
priority over text fields. So does a named key, such as `enter`, `escape` or
`pageup`. While a text field has focus, aws-tui handles that key and the field
does not receive it. A single printable character, such as `o` or `Y`, goes
to a focused text field first.

These actions always let a focused text field have their key: `athena.cancel`,
`pane.exit_multiselect`, `pane.filter`, `pane.fuzzy_find`, `pane.mark_up`,
`pane.mark_down`, `pane.modal_left` and `pane.modal_right`. `app.quit` also
yields its printable key `q` to a text field, so `q` types a letter there.

Text fields use `ctrl+a`, `ctrl+c`, `ctrl+d`, `ctrl+e`, `ctrl+k`, `ctrl+u`,
`ctrl+v`, `ctrl+w`, `ctrl+x`, `ctrl+y` and `ctrl+z` for editing. Do not move
an action to one of these keys. The field would lose that editing command.

`Ctrl+C` in an editable text field on the base screen copies the selected
text. With nothing selected it does not quit, so a running transfer is not
cancelled. aws-tui shows the hint "Ctrl+C does not quit from a text field.
Leave the field, then press q to quit." Modal screens keep their own key
handling, and a read-only text area keeps the default quit keys.

The default map already binds `ctrl+k` to `app.command_palette`. `Ctrl+K`
opens the palette from a text field, and the field does not receive its
`ctrl+k` edit (delete to the end of the line). This is the default way to open
the palette while a text field has focus: `:` goes into the field as text. To
give `ctrl+k` back to text fields, bind the palette to `:` alone:
`"app.command_palette" = ":"`. Then open the palette from outside the field.

S3 object details defaults to `Ctrl+O`. To keep `Ctrl+O` for another action,
move object details to a key that text fields do not use. For example, set
`"pane.object_details" = "ctrl+l"` in `[keybindings]`. Choose another unused
key if your overlay already uses `Ctrl+L`. The named **S3 object details**
palette entry keeps the same focused-row and read-only guards.

Traditional ANSI input does not distinguish `Ctrl+I` from `Tab`, `Ctrl+H`
from `Backspace`, or `Ctrl+M` from `Enter`. Enhanced keyboard protocols can
distinguish them. Collision validation compares key names and does not detect
these byte aliases. Test custom shortcuts in your terminal.

To move pane copy, choose a key that no other action uses, for example
`"pane.copy" = "o"`. Bare `y` is not free: `glue.copy_table_ref` uses it.

The bindings that are wired today include:

- `q`, `Ctrl+C`, `Tab` / `Shift+Tab`, `↑/↓` (and `j/k`), `Enter`, `Backspace`, `left`, `→`.
- `r`, `a`, `?`, `:`, `t`, `T`, `,` (comma → Settings), `c`, `d`, `x`.
- `U` (Shift+U), `Alt+U`, `S` (Shift+S), `A` (Shift+A), Glue `1` / `2` / `3`, Athena `1` / `2` / `3` / `4`.
- `F`, `G`, `y`, `Q`, `W`, `C`, `D`, `i`, `V`, `Ctrl+Enter`, `Esc`, `l`, `p`, `P` (Shift+P), `Space`, `f`, `Shift+↑`, and `Shift+↓`.

### 2.1. Migrating custom x bindings

EMR cancellation uses `x` by default. If your existing custom map assigns `x`
to another action, explicitly remap `emr.cancel` to a distinct unused key.
For example, keep deletion on `x` and move cancellation to `z`:

```toml
[keybindings]
"pane.delete" = "x"
"emr.cancel" = "z"
```

Collision validation applies to the whole keymap across services, including
actions for pages that are not currently mounted. Without the explicit remap,
the conflicting `x` binding is rejected: the app logs the validation error and
falls back to the entire default keymap. Other custom bindings in the same
overlay are also discarded. Choose a different unused key if your map already
uses `z`.

### 2.2. EMR log destination and follow bindings

With the EMR logs pane focused, `Ctrl+S` (`emr.logs.source`) cycles configured
S3/CloudWatch destinations, and `Ctrl+Alt+L` (`emr.logs.follow`) starts or stops
CloudWatch follow. Stop remains available during a pending read. Both commands
also use the Commands hints and command palette; outside logs they require
logs focus. Follow requires enabled CloudWatch, while cycling requires two
configured destinations. `f` edits the filter and `Shift+F` resets it; CloudWatch
filter edits affect only loaded retained data and make no AWS request.

Custom keybindings replace defaults, for example:

```toml
[keybindings]
"emr.logs.source" = ["ctrl+f"]
"emr.logs.follow" = ["ctrl+n"]
```

Choose keys unused by the rest of your overlay. Existing collision validation
rejects conflicting overrides and falls back to the default map. Hints display
the resolved keys. See [EMR Serverless logs](services/emr-serverless.md#21-cloudwatch-source-and-loaded-data)
for source states, limits, late-arrival behavior and credential recovery.

## 3. Action IDs

The `wired?` column marks whether `AwsTuiApp` currently registers a
matching `ActionRegistry` handler. Use these IDs in your keybinding overrides.

| Action ID | Default key | Wired? | What it does |
|---|---|---|---|
| `app.quit` | `q` / `ctrl+c` | yes | Graceful shutdown |
| `app.open_settings` | `,` | yes | Open the Settings navigation page |
| `app.transfer_history` | `ctrl+t` | yes | Transfer history and recovery |
| `app.focus_transfers` | none (`Unbound`) | yes | Focus active transfer controls from the palette; configurable in `[keybindings]` |
| `app.command_palette` | `:` / `ctrl+k` | yes | Open the command palette |
| `app.workspaces` | none (palette only; not remappable) | yes | Manage saved navigation workspaces and bookmarks |
| `app.overview` | none (palette only; not remappable) | yes | Open the read-only scoped overview |
| `app.help` | `?` | yes | Help overlay |
| `app.themes` | `t` | yes | Open theme picker modal |
| `app.cycle_theme` | `T` (`shift+t`) | yes | Cycle to next theme without opening the modal |
| `app.swap_source` | `S` (`shift+s`) | yes | Switch the focused S3 pane source, or rebuild the current single-context AWS service under the next profile |
| `service.open.s3` | none (`Unbound`) | yes | Go to S3 when the active connection supports it; configurable in `[keybindings]` |
| `service.open.athena` | none (`Unbound`) | yes | Go to Athena when the active connection supports it; configurable in `[keybindings]` |
| `service.open.glue` | none (`Unbound`) | yes | Go to Glue when the active connection supports it; configurable in `[keybindings]` |
| `service.open.emr-serverless` | none (`Unbound`) | yes | Go to EMR Serverless when the active connection supports it; configurable in `[keybindings]` |
| `pane.move_up` / `pane.move_down` | `up` / `down` (also `k` / `j`) | yes | Move cursor |
| `pane.descend` | `enter` | yes | Descend into folder / bucket |
| `pane.ascend` | `backspace` | yes | Parent path |
| `pane.mark_up` | `shift+up` | yes | Toggle the mark on the row the cursor leaves, then move up; a focused text editor selects text instead |
| `pane.mark_down` | `shift+down` | yes | Toggle the mark on the row the cursor leaves, then move down; a focused text editor selects text instead |
| `pane.switch_focus` | `tab` | yes | Cycle the active page's focus ring |
| `pane.switch_focus_back` | `shift+tab` | yes | Cycle the active page's focus ring in reverse |
| `pane.object_versions` | none (palette only; not remappable) | yes | Palette: **S3 object versions**; inspect/download exact historical content or recover to a different new key |
| `pane.upload_folder` | none (palette only; not remappable) | yes | Palette: **Upload folder to S3**; review a selected local tree before per-object upload to the opposite S3 pane |
| `pane.sync_folder` | none (palette only; not remappable) | yes | Palette: **Sync folder to S3**; compare a selected local tree, omit operations with Space, and confirm conditional creates/updates |
| `pane.object_details` | `ctrl+o` | yes | Inspect current S3 object properties without content download or mutation |
| `pane.quick_look` | `space` (normal mode) | yes | Preview bounded structured content and cache a raw prefix of at most 64 KiB |
| `pane.filter` | `/` | yes | Local loaded-name filter |
| `pane.clear_filter` | none (palette only; not remappable) | yes | Palette: **Clear pane filter**; show every loaded row again |
| `pane.sort` | none (palette only; not remappable) | yes | Palette: **Sort loaded entries**; order loaded rows by name, size or modification time |
| `pane.fuzzy_find` | `ctrl+p` | yes | Find loaded entries |
| `pane.enter_multiselect` | `v` | yes | Enter focused-pane multi-select mode without marking |
| `pane.toggle_select` | `space` | yes | Toggle cursor mark; physical shared Space opens Quick Look outside multi-select |
| `pane.select_all` | `a` | yes | Add marks to filtered real rows; physical shared a retries credentials in error/source contexts |
| `pane.clear_selection` | `u` | yes | Clear all marks, including hidden rows, and retain mode |
| `pane.exit_multiselect` | `ctrl+v` | yes | Clear marks and exit mode; yield to editor paste |
| `pane.copy` | `c` | yes | Copy marked entries to other pane |
| `pane.move` | `m` | yes | Review a move to the opposite pane, or rename one captured entry |
| `pane.delete` | `d` | yes | Delete marked entries (confirms) |
| `pane.new` | `n` | yes | Review creation of a folder in the focused directory; cannot create buckets |
| `pane.refresh` | `r` | yes | Re-run `provider.list()` |
| `pane.copy_entry_path` | `p` | yes | Copy the cursor entry's full path to the clipboard; keyed and palette-visible (**Copy cursor entry path**, file manager only) |
| `pane.copy_path` | `P` (`shift+p`) | yes | Copy the pane's current path to the clipboard; keyed and palette-visible (**Copy pane path**, file manager only) |
| `auth.authenticate` | `a` | yes | Retry the active source after external credential repair; never launches login or writes credentials |
| `emr.next_application` | `A` (`shift+a`) | yes | Cycle to the next EMR application |
| `emr.cancel` | `x` (when EMR page mounted) | yes | Confirm the exact selected active run before requesting cancellation; never retries automatically. |
| `emr.clone` | `c` (when EMR page mounted) | yes | Open the EMR clone-job-run modal pre-filled from the focused run. |
| `emr.dashboard.open` | `U` (`shift+u`) | yes | Review the selected Spark/Hive run before requesting a fresh browser link |
| `emr.dashboard.copy` | `alt+u` | yes | Review the selected Spark/Hive run before requesting fresh-link clipboard delivery |
| `emr.new_job` | `N` (`shift+n`) | yes | Review a new Spark job for the selected application; no source run is required |
| `emr.logs.source` | `ctrl+s` (when EMR logs pane focused) | yes | Cycle configured S3/CloudWatch log destinations |
| `emr.logs.follow` | `ctrl+alt+l` (when EMR logs pane focused) | yes | Start/stop following the selected CloudWatch stream |
| `emr.logs.filter` | `f` (when EMR logs pane focused) | yes | Open the EMR logs filter modal |
| `glue.catalog` | `1` | yes | Select the Glue Catalog view |
| `glue.jobs` | `2` | yes | Select the Glue Jobs view |
| `glue.crawlers` | `3` | yes | Select the Glue Crawlers view |
| `glue.choose_run_state` | `F` (`shift+f`) | yes | Focus and open the Jobs run-state selector |
| `glue.choose_crawler_state` | `G` (`shift+g`) | yes | Focus and open the Crawlers state selector |
| `glue.compare_tables` | `ctrl+g` | yes | Open a read-only comparison with explicit, independent Left/Right table selection |
| `glue.copy_table_ref` | `y` | yes | Copy the selected table's canonical identifier and source identity |
| `glue.open_s3_location` | none (palette only; not remappable) | yes | Open the selected Glue table's S3 location under the exact source connection and region |
| `glue.query_in_athena` | `Q` (`shift+q`) | yes | Open the selected Glue table in Athena and prefill exact quoted `SELECT * ... LIMIT 5` SQL without executing it |
| `glue.time_travel_in_athena` | `V` (`shift+v`) | yes | Open the selected visible Iceberg snapshot in Athena and prefill exact bounded `FOR VERSION AS OF` SQL without executing it |
| `glue.load_more` | `l` | yes | Fetch the next page for the focused Glue list |
| `glue.iceberg_info` | none (button or palette; not remappable) | yes | Explain loaded metadata, pin snapshot A and compare it with selected B without another query |
| `athena.query` | `1` | yes | Select the Athena Query view |
| `athena.history` | `2` | yes | Select the Athena History view |
| `athena.results` | `3` | yes | Select the Athena Results view |
| `athena.saved` | `4` | yes | Select the Athena Saved view |
| `athena.choose_workgroup` | `W` (`shift+w`) | yes | Focus and open the Workgroup selector |
| `athena.choose_catalog` | `C` (`shift+c`) | yes | Focus and open the Catalog selector |
| `athena.choose_database` | `D` (`shift+d`) | yes | Focus and open the Database selector |
| `athena.insert_table_ref` | `i` | yes | Insert the same-source typed table clipboard value into the query editor |
| `athena.execute` | `ctrl+enter` | yes | Submit validated, read-only editor SQL |
| `athena.cancel` | `escape` | yes | Stop interrupts query submission or stops an active app-owned Athena execution |
| `athena.sql_authoring` | `alt+e` | yes | Open the SQL authoring menu |
| `athena.complete` | `ctrl+space` | yes | Offer bounded current-context suggestions at the cursor |
| `athena.format_sql` | `ctrl+alt+f` | yes | Format SQL as an undoable layout edit |
| `athena.open_sql` | `ctrl+alt+o` | yes | Open a local UTF-8 SQL file |
| `athena.save_sql` | `ctrl+alt+s` | yes | Save to the current or chosen local path |
| `athena.save_sql_as` | `ctrl+alt+shift+s` | yes | Save to another local path |
| `athena.insert_snippet` | none (`Unbound`) | yes | Insert a named local snippet at the cursor |
| `athena.save_snippet` | none (`Unbound`) | yes | Store current SQL in the local snippet library |
| `athena.load_more` | `l` | yes | Fetch the next page of the focused Athena list or of the selected result |
| `athena.inspect_cell` | `alt+enter` | yes | Inspect complete original selected cell |
| `athena.export_results` | `alt+x` | yes | Review and export loaded or complete results to a local file |
| `athena.copy_cell` | `alt+c` | yes | Copy original selected cell as JSON |
| `athena.copy_row` | `alt+shift+c` | yes | Copy selected row as a JSON array |
| `athena.filter_results` | `alt+f` | yes | Filter already loaded rows literally |
| `athena.sort_results` | `alt+s` | yes | Cycle selected column string sort and reset |
| `athena.reset_results` | `alt+r` | yes | Clear local filter and sort |
| `athena.open_result_location` | none (palette only; not remappable) | yes | Open a validated successful Athena result artifact in S3 under its exact source identity |
| `athena.open_in_glue` | none (palette only; not remappable) | yes | Open the one unambiguous visible query table in Glue |
| `pane.modal_left` | `left` | yes | Route left-arrow modal or pane navigation |
| `pane.modal_right` | `right` | yes | Route right-arrow modal or pane navigation |

Rows with a default key, and rows marked `none (Unbound)`, are registered by
`KeymapStore.DEFAULT_BINDINGS` and can be remapped in `[keybindings]`.
Rows marked `not remappable` are registered only in `ActionRegistry`.
An entry for one of them in `[keybindings]` is an unknown action. aws-tui then
ignores the whole `[keybindings]` table and uses the default keys
([§2](#2-customizing)).
The Iceberg **Info** button runs `glue.iceberg_info` without the palette.

Modal and selector cancellation remains locally owned by each overlay and uses
`Escape`; it is intentionally not a configurable App action.

All live App-level bindings are installed through `BindingResolver`, except
Textual's built-in `Ctrl+Q` quit ([§1.7](#17-app)). They include `Shift+↑` /
`Shift+↓` for toggle mark and move. Their `pane.mark_up` / `pane.mark_down`
entries may be rebound through `[keybindings]`.

> **Commands pane** — the bottom legend has exactly one compact content row at
> wide and narrow supported widths. Service commands precede global commands,
> and each content-sized chip exposes a tooltip with the full shortcut, effect,
> execution or mutation behavior, and any unmet prerequisite.

> When all hints do not fit, lower-priority entries are removed deterministically instead of wrapping.
> `[:] more` and `[q] quit` remain visible, and `[:] more` opens the service-scoped command palette.
> Clicking an enabled visible chip dispatches the same registered action as its shortcut and command-palette entry; disabled chips remain inert.
>
> Chips do not enter the Tab sequence. Hidden actions remain bound and palette-visible.

## 4. Modal Forwarding for Enter Escape and Arrow Keys

Textual dispatches App-level `priority=True` bindings *before* modal
screen bindings. Without that, pressing `Enter` inside the theme
picker or confirm modal would fire the dual-pane `descend` action and
never reach the modal's confirm handler.

The app forwards supported actions to the active modal and consumes the keys even when the modal has no handler for them. Arrow actions route to the palette, focused Input/TextArea, or modal before pane navigation. When a dialog has no Up/Down handler of its own, Up and Down move its focused list or scroll its focused scroll area. In **Find loaded entry** (`Ctrl+P`), Up and Down move the result highlight while the search field keeps the focus. In **Workspaces and bookmarks**, they move the list highlight while the name field keeps the focus.

`Shift+Up` and `Shift+Down` are not priority bindings. A focused text editor, such as the Athena SQL editor, receives them first and selects text. The file panes take no focus, so the keys still reach them and toggle marks as the cursor moves.

Enter has separate routing. In a focused editable multiline editor, Enter replaces the selection with a newline; a read-only editor consumes it without editing. Other focused modal buttons or modal-specific handlers receive Enter. If no handler applies, Enter is swallowed.

Backspace deletes text when an Input or TextArea has focus. Otherwise, it tries the modal's cancel or close handler. Escape remains locally owned by each overlay. These routes prevent hidden pane navigation.

## 5. Loaded listing controls

`/` opens the focused file pane's case-insensitive name filter. Typing updates
rows immediately; Escape or Done retains the query. Clear in the editor or pane
restores all loaded rows. The pane displays the literal query and real-entry
match counts; `..` stays first and reachable even with zero matches.

`Ctrl+P` searches every loaded real entry, including hidden rows. Prefix and
substring matches precede subsequence matches. Enter selects without opening,
reading, or navigating. Escape changes nothing. Selecting a hidden result clears
the filter and reactivates retained hidden marks; find never changes marks.
Obsolete results after a listing replacement cannot be committed.

Choose **Sort loaded entries** in `:` / `Ctrl+K` for Name, Size, or Modified,
each ascending or descending. There is no default sort shortcut. The parent
stays first; missing size/time metadata stays last in both directions. Metadata
ties use ascending name order. Name compares casefolded text then original text.

Filtering and sorting preserve cursor identity where visible and make no provider
calls. Navigation, source replacement, and committed credential recovery reset
the filter; refreshing the same directory preserves it. The chosen sort lasts
for the pane lifetime, including navigation, refresh, and source changes. Only visible real marks
contribute to transfer targets until Clear restores hidden marks.

## 6. Transfer history binding migration

`app.transfer_history` defaults to `Ctrl+T`. An existing custom action bound to
that key must move to another key, or explicitly remap/disable the new action:

```toml
[keybindings]
"app.transfer_history" = ["ctrl+b"]
```

Custom bindings replace defaults. A new collision is rejected under the same
strict rules as other actions. An invalid table falls back to the default map,
and aws-tui writes a warning to its log. Choose a free key before saving the override.
Check the [terminal alias guidance](#2-customizing) before choosing that key.
