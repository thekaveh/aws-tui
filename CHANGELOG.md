# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

The Unreleased section is the promotion queue for the next package release. Entries may reside on ``develop`` before promotion to ``main``; inclusion here does not by itself claim that every entry has landed on ``main``.

### Changed

- The PyPI distribution is named `thekaveh-aws-tui`. PyPI declined `aws-tui` as too close to an existing project. The command is still `aws-tui`, and the import package is still `aws_tui`.

- Maintenance: the release workflow restores the docs dependency group before its documentation checks, `scripts/cut-changelog.sh` keeps the `[Unreleased]` intro under the fresh heading, the wiki sidebar keeps each group as its own list item, the docs group declares `mkdocs`, and the test suite no longer reads the developer's own configuration folder or AWS files.
- Maintenance: tests no longer read the theme files of the user who runs them; the generated MkDocs configuration fails a strict build on an unrecognized relative link; the install guide says where to get `uv` and how to update it; the unused `AthenaPageVM.refresh_for_credential_recovery` is removed.
- Dependency updates: reactivex 6.1.2 (the declared range now admits 6.x), docutils 0.23.1, which closes two security alerts, mkdocs-material 9.8.3 and pyyaml 6.0.5. The Pages and release workflows use `actions/upload-pages-artifact` 5.0.1 and `peter-evans/create-pull-request` 8.1.4.
- Maintenance: the layer check also catches a banned module imported by name (`from aws_tui.infra import aws_session`), runs without syncing the development environment, and runs once per CI gate instead of twice. The release workflow loses its unused tag-push branches.
- Maintenance: end-to-end journeys 3 and 5 now fail when connection teardown, its hub message or delete-after-Cancel regresses; tests that create Git commits ignore the developer's global and system Git configuration; the EMR guide states the 1,000-run limit of the runs list, the keybindings guide says that the default palette binding takes `Ctrl+K` from text fields, and the service guide lists the app routes a new service still needs.
- Maintenance: test hygiene. Composition tests close their log sink, snapshot content guards no longer match the window title, tests that read repository files run from any working directory, the first-run keyboard test waits on each state it reads, and a duplicate Athena narrow snapshot is removed.
- Maintenance: the guides now say which transfers save History summaries (copy, move, delete and History retry with verified connections; not folder uploads, syncs or version transfers), that `c` and `m` always refuse conflicts (only History **Retry copy** offers Skip and Rename), and that an S3 folder delete stops after 10,000 objects or 100 listing pages and reports how many it removed. Before, they promised History and Recovery for every transfer and did not give the delete limit.
- Maintenance: the keybindings and platform guides now say that `Ctrl+Enter`, `Ctrl+Space`, `Alt+Enter` and `Ctrl+Alt` shortcuts need a terminal that reports them (the kitty keyboard protocol), that `Alt` shortcuts need Option as Meta on macOS, and which fallbacks always work (the command palette, the SQL menu, Run and Start follow). Before, they said the defaults avoided terminal-specific modifiers.
- Maintenance: the Athena guides now describe demo-shared as the demo seeds it (a working `shared-insights` workgroup and a disabled `shared-retired` one; the demo-shared denial is in Glue Crawlers) and list table functions and non-subquery LATERAL targets among the refused SQL. The keybindings guide shows **Workspaces and bookmarks** and **Scoped overview** as palette only, and the cookbook says `Shift+T` cycles all ten built-in themes. Before, the guides claimed a demo-shared Athena denial and demo managed output.
- Maintenance: the platforms guide and the overview page now say where to report bugs and vulnerabilities, the service guide lists the key and focus routes a new page needs, the release recipe updates and stages SECURITY.md, and `cut-changelog.sh` points to the release steps instead of a README status line that no longer exists.
- Maintenance: the connection guides now describe the startup fallback: when the selected connection fails, aws-tui tries the other connections in order and opens the first that works, which can be another account; `Shift+S` then skips the failed connection, and **Retry active source credentials** acts on the connection that opened (after a fallback to local files, on the last connection that startup switched to). Before, the cookbook said an expired SSO profile made the app mount local panes. The `http://` MinIO examples now keep `verify_tls = true`; before, they set `false`, which has no effect on http and raised a TLS warning at every launch.
- Maintenance: the theming guides now say that a Textual palette name redefined in `theme.tcss` also reaches widgets and dialogs that open later, and the token table marks which tokens are Textual palette names; the service guide lists the `aws_tui.demo` import ban and allows any `aws_tui.vm` module; the cookbook links the palette token table; the contract ledger lists the private Textual hooks that theme validation and the paste guard use and marks the pins in sections 16 and 19 as historical; the release workflow comment calls the `pypi` dispatch the routine publish path.
- Maintenance: the tests now catch a drifted developer-tool pin in the dependency ledger, a missing Glue snapshot cell, a quit that does not cancel a blocked S3 listing, and a child process that imports another checkout's code, and they no longer read the host's CA bundle, endpoint and retry variables.
- Opening another folder while a listing is still loading now stops the older listing call instead of letting it run to the end (#620). A cancelled listing still waits until the provider call has ended.
- `config.toml` refuses a key or table that aws-tui does not know, and the setup screen and Settings name it. Before, a misspelled `protected` was ignored and the connection stayed unprotected. A file with extra keys must be repaired once; keep notes as `#` comments.
- A change made in the app keeps the comments and layout of `config.toml`. Before, every save rewrote the file without them.
- The ten built-in themes no longer carry 21 rules that matched nothing: `.hint-sep`, `.content-placeholder`, `#athena-results-status` and the `Select` rules of the Glue and Athena pages, which have no `Select` widget. Nothing on screen changes.
- Remove unused file-manager request commands and orphan signals. Navigation, copy, move and delete retain their existing behavior.
- `S3Service` requires `hub`; its late-binding method is removed. Composition already passed the hub.
- The Athena and Glue pages, the Commands legend, Quick Look and the command palette now listen only to their own view models, not to every message in the app. Nothing on screen changes.

- An unreadable `~/.aws/config` or credentials file contributes no profiles, as the AWS CLI rejects it; the app reports the file as invalid instead of listing the profiles parsed before the bad line.
- Dependency updates: platformdirs 4.16.0, pyarrow 26.0.1 and regex 2026.12.19; for development, ruff 0.17.8 (with its pre-commit hook), mypy 2.5.0, moto 5.2.7, pip 26.3.1, shellcheck-py 0.12.0.1 and types-aiofiles. The lowest allowed sqlglot is now 30.23.0 (was 30.13.0): older versions refuse harmless SQL comments, so the minimum-version tests failed.
- sqlglot is locked at 30.41.0 (was 30.35.0). In a fuzz comparison of 500,000 texts, the read-only Athena check accepted the same number of texts with each version from 30.35.0 to 30.41.0 and accepted no write. It also gives the same result for 30 `SHOW` forms with 30.35.0 and 30.41.0. With sqlglot 30.39 or newer, a deeply nested query is still refused as "nested too deeply" instead of "could not be parsed"; the same holds for a deeply nested Iceberg partition type.
- Demo S3 objects are 14 MB or less, so a demo download writes at most that much to disk. The largest seeded object was 1.3 GB, and the install guide's "142 MB" was wrong.
- The guides now match the app in these places. Remap examples no longer suggest `Ctrl+E` or `Ctrl+Y`, which the app's text editors use; a remap to a modified key takes priority over text fields. One unknown or palette-only action in `[keybindings]`, such as `app.workspaces`, makes aws-tui ignore the whole table. A token redefined in the theme overlay `theme.tcss` does not change the theme's own rules, but a Textual palette name such as `$accent` also reaches widgets and dialogs that open later; the overlay examples now change real widgets, and three theme accents were wrong. A hand-added connection joins `Shift+S` at the next press, and an unreadable `config.toml` or shared AWS file opens connection setup at startup. Moving a versioned S3 object is refused, and the 1,000-entry batch limit also applies to delete. CloudWatch follow rereads the last five minutes every 15th poll, and Glue partition pages use Glue's page size. The guides also name the Iceberg tabs as the app shows them, list `PageDown` for more EMR runs and the Athena **Reuse** button, and show the full crash-dump format. Theme loading and the EMR and Glue internals moved to the maintainer guides.
- Maintenance: the guides now match the app and the release steps. Releasing 4.1 and 4.4 show the right number of steps on the Pages site (a docs test now catches list items indented less than four spaces under a numbered step); a stopped release starts again with a new dispatch, not a re-run; the Homebrew switch waits for the tap bootstrap; a local wiki push uses the key file's path; and the ledger points to section 20 and the workflow files for current action pins. Other pages now cover log-filter validation, the Original AWS CSV condition, cancelling a delete batch, the Bookmark and Open Tab steps, Ctrl+digit in older terminals, and credential retry after a startup fallback. `make docs-test` runs the cairo raster tests on macOS.
- Maintenance: the guides now match the app for Athena focus and keys, sync pattern quoting, Shift+arrow and modifier-click marking, the built-in Ctrl+Q quit, XDG folders on macOS, which transfers save a History summary, the DuckDB download size, connection protection in the add-a-service template and its routing checklist, Iceberg tab state, icon-only controls and which layer builds SDK sessions.
- Maintenance: the copy, move and delete confirmation tests wait until the focused pane shows its rows and the dialog's first focus has landed before they press a key. Before, they counted `pilot.pause()` calls, so on a slow machine a key could reach a pane that was still loading, or Enter could press Cancel.
- Maintenance: the guides now match the code for the service-extension steps for recovery and workspaces, where Open Athena result in S3 and History results are offered, the Stop and open-in-editor glyph buttons, the EMR `r` key, macOS XDG support by platformdirs version, the clean-install release step, the layer diagram and arrow list, and the dev script (it does not reload theme files); the S3 test snippet keeps TLS verification on, and the dev-dependency comment matches the caps.
- Maintenance: three UI tests (the Settings add-form keyboard path, EMR run visibility after a refresh, and journey 6's EMR source switch) wait on predicates instead of asserting right after a key press, and journey 6 checks that the picker shows the other connection. Before, they could fail when a refresh came late, and journey 6 passed while the picker showed Loading... or an error.
- Maintenance: the guides now say that Query and History detail both show reused-result state, how to load History rows and reach `demo-shared`, how the Glue comparison pages its listings and how `Tab` replaces `Ctrl+1` / `Ctrl+2`, what S3 version listing counts, that an S3 rename keeps storage class and encryption, which repository holds the Homebrew switch, and that the docs checks need Cairo. The CI and pyproject comments now describe every pre-commit hook and the services layer rule correctly.
- Maintenance: the guides now draw the layer arrows the layer check enforces, keep the wiki deploy key outside the checkout, name the ledger section with the current pins, show what a Settings save writes, say what fails for folder copies on native Windows, describe the Settings form and config-file checks separately, give the DuckDB extra for a bootstrapped checkout, and say that closing History or Recovery cancels its retry.
- Maintenance: the EMR master-detail and source-switch tests assert the exact run and application, the file-pane error test checks what the pane shows, and the hero renderer tests run from any folder.
- Maintenance: the docs build leaves links inside code blocks and code spans as written, so the Homebrew tap README template keeps its link on the site and the wiki. The guides list two more routes a new service needs, give the Iceberg Files tab columns, put `Tab` before `Shift+S` in the Athena demo steps, say where the Athena query status line shows the file name, and explain how to turn off checksum trailers for an S3-compatible service that rejects them. The operation-states diagram shows cancellation from RUNNING and from the EMR states before RUNNING.
- Maintenance: the EMPTY pane guard checks the placeholder itself, not the footer summary, and the LOADING placeholder test puts the pane in the loading state.
- Maintenance: the docs build reads a line that starts with a three-backtick code span as inline code, not as a fence; the Settings tests cover a failed or overtaken read after an edit and the delete of the failed startup source while no file panes show; and the Iceberg guard covers all six views and the widest plan line.
- Maintenance: tests that failed only on a busy machine wait for the condition they need: the connection form's focus tests, the EMR job form, the Quick Look preview, the copy and delete confirmations and the EMR log filter limit.

### Removed

- Auto-discovered AWS profiles are no longer written into `config.toml`; the unreachable `materialize()` helper is removed.
- The transfer journal no longer contains code to record and replay multipart upload parts. Nothing in the app used it, and multipart resume stays unsupported.
- Dead code in the file panes: a second hub subscription for transfer cancel requests (the transfer runtime already handles them) and a set of active transfer IDs that nothing read. Cancelling a transfer works as before.
- `PaneVM.delete_marked`, a second delete path that nothing in the app called. The file panes delete through `DualPaneVM.delete_in_focused`, whose tests now also cover a marked `..` row and a navigation during the delete.
- View-model and domain members that only tests called: `ThemePickerVM.next_theme` (it had already drifted from what Shift+T does), `RootVM.build_service_vm`, `EntryVM.toggle_mark_command`, `QuickLookVM.find_command`, `S3ConnectionFormVM.revert_command`, `IcebergPreviewVM.needs_load`, `IcebergInspector.partition_spec`, `S3CompatForm.is_valid` (a presence check that the live connection-form validators replaced) and the `TransfersVM` byte totals (`total_bytes_done`, `total_bytes_total`), whose only reader was a status bar removed earlier. Nothing the user sees changes.

### Fixed

- Pressing Run again while an Athena query runs no longer stops it and starts a second, billed query.
- Athena restores a remembered workgroup, catalog or database that is past the first page of its list when it reopens, and keeps the remembered choice when a page of the list fails. Before, it selected the first row and forgot the remembered one.
- Athena History and Saved no longer offer Load more during a refresh, and a refresh no longer shows the list as empty before it finishes.
- Enter in the Athena query options dialog toggles the reuse switch and applies the options from the age field.
- The Athena export completion message appears as a standard aws-tui toast instead of Textual's own notification.
- Opening a Glue table reports the provider's error when a later page of databases or tables fails, instead of "discovery did not complete".
- EMR Serverless: the runs poll keeps the pages loaded with load more and the run selected on them, so the detail and logs stay on that run. Before, each poll cut the list back to its first page.
- EMR Serverless: the job detail pane keeps every row and its scroll position while it refreshes a running job, instead of showing "loading…" on each poll.
- EMR Serverless: a narrow logs pane shows whether the log filter is on or off.
- File manager: the first click on the other pane's cursor row only moves the focus; it no longer opens the row or goes up a folder.
- File manager: the copy, move and delete chips follow the focused pane after a switch between panes.
- Transfers: a skipped folder or empty file no longer shows as streaming.
- A local folder that the operating system refuses shows file-permission advice instead of AWS credential advice.
- Leaving or closing the file manager no longer waits for the folder listing that follows a move, rename or new folder.
- Settings: the connection protection list updates when an S3 connection is added, edited or removed on the same page.
- The Parquet preview worker no longer imports modules from the folder aws-tui was started in.
- When an overwrite fails and the original cannot be put back, the record of its hidden backup is kept, so the next start restores the original.
- Replacing an existing export file keeps that file's permissions instead of making it private.
- Copying, moving, renaming and deleting files, and deleting folders, works in folders on file systems without a no-replace rename (NFS, WSL2 `/mnt/c`, ecryptfs, some FUSE). Copying, moving or renaming a folder there fails with a clear message instead of "Invalid argument".
- A transfer-history save that was killed no longer leaves its temporary file behind for good; the next save removes it.
- Leaving the Athena page while its export dialog is open no longer ends aws-tui with `NoMatches`. A refresh of the dialog that was queued before could run while the dialog was being removed.
- The command palette finds an action by the name its Commands legend chip shows, for example `run`, `stop`, `themes`, `next theme`, `switch pane` or `switch app`. Before, typing a chip name found nothing for six actions.
- Credential recovery notices and the local-fallback notice say to open the command palette and choose **Retry active source credentials**, which works on every page. Before, they said "press a to retry" or "press r in a pane to retry", but on EMR Serverless `a` opens the application picker, in an idle file pane `a` selects all rows, and after the local fallback `r` only lists the local panes again.
- During first run, the connection list stays disabled while a selection checks its credentials. Before, the list was rebuilt enabled, so a second click started a second check.
- The EMR job-run detail header shows the arrow glyph for SUBMITTED, SCHEDULED and QUEUED runs, as the runs list does. Before, it showed `?`.
- S3 file-manager and EMR Serverless requests carry the `aws-tui/<version>` user agent, as Athena and Glue requests already did, so CloudTrail and S3 access logs can attribute them.
- **Clear history** keeps an interrupted overwrite whose backup no start has checked yet, so the next start can still restore the original file. Before, Clear deleted that record, and the original stayed only in the hidden `.aws-tui-backup-<id>` entry.
- Editing an S3-compatible connection whose keys cannot be read no longer ends aws-tui. The pane keeps its current source, and a notice says that authentication is required. Before, the app exited, and the other pane was not reloaded.
- Up and Down now move the focused list or scroll area of a dialog that has no keys of its own, for example the SQL authoring choices, the move review paths, the EMR clone review and the EMR dashboard. In **Workspaces**, Up and Down move the list highlight while you type a name. Before, the keys did nothing.
- `Enter` in a field of the EMR **Clone** or **New job** dialog opens the review, as the EMR guide says. Before, it showed "Review the clone before submitting".
- `Enter` in the EMR dashboard review dialog toggles **Access system profile logs**, and in **Attempt** runs the action that the dialog opened with, **Open** or **Copy**. Before, `Enter` did nothing there.
- After **Open** or **Copy** in the EMR dashboard review dialog, the focus returns to the control that started it, and `Enter` during the request does nothing. Before, the focus moved to **Close**, so the next `Enter` closed the dialog, and during a request it also cancelled the request.
- `Enter` on **Show all** or **Match case** in the EMR log filter dialog turns the switch on or off. Before, it applied the filter and closed the dialog with the switch unchanged.
- `Enter` in the destination field of the Athena export dialog starts the review, as **Review** does, and `Enter` on the replacement switch turns it on or off. Before, `Enter` did nothing there.
- Backspace closes the Help dialog. Before, it did nothing there.
- Left and Right move between the buttons of the filter, find and sort, new folder and rename, move review, folder upload, sync, S3 object details, S3 versions and Glue comparison dialogs. Before, the keys did nothing in those dialogs.
- After the Athena export dialog refuses a review, for example for an empty path or a missing folder, the path field has the focus again. Before, no control had the focus.
- `Enter` in a Glue comparison region field applies that region, as **Apply region** does. Before, `Enter` did nothing there.
- A second Athena Stop that succeeds after a failed one now clears the old error, and the page stays exportable. Before, the stale "Athena query request failed" made export fail and blocked the Glue and S3 handoffs until the next Run.
- After an Athena cancel that reported a stop failure, opening History results no longer blocks export. Before, every export failed and the S3 and Glue handoffs were refused.
- If you leave the Saved tab while a prepared statement loads, the selection now clears. Before, the detail stayed loading and Athena handoffs were refused as "busy" until you opened Saved again.
- Reaching the 10,000-row Athena result limit now keeps the loaded rows and shows the safety-limit marker. Before, the pane switched to the error "Athena result row safety limit reached".
- A declined or cancelled retry of a draft restore now keeps the warning that explains why Run is disabled. Before, Run stayed disabled with no explanation.
- EMR Serverless: a run-list refresh after a cancelled refresh keeps every loaded page and the selected run. Before, the list shrank to the pages the next refresh read, and the selection, detail and logs moved to the top run.
- EMR Serverless: choosing the application already shown in the picker keeps the selected run, its loaded log lines and follow. Before, the selection moved to the first run and the logs were cleared.
- File manager: a finished copy or delete refreshes only the folder it worked in, and items that fail to delete stay marked, as after a move. Before, it reloaded the folder the pane showed by then, which cleared marks, moved the cursor to the top row and expired a pending confirmation review.
- The "Transfer history could not be saved." warning in the transfer history dialog now has its own line, so the record count and load errors stay visible, and a full **Clear history** ends it. Before, the warning replaced the status line for the rest of the session.
- When the **Workspaces** dialog saves, renames, deletes or bookmarks but cannot read the library again, its status line now says that the library state could not be confirmed and asks for **Refresh**. Before, it showed only **Saved.**, **Renamed.** or **Deleted.** while the list was out of date, and the warning toast that said so was behind the dialog.
- The S3 object details, transfer history and EMR dashboard review dialogs now show the clipboard outcome in their own status line: copied, helper failed, sent only through OSC 52, or not copied. Before, only a toast showed it, the open dialog covered that toast, and the dashboard review said "check the clipboard outcome".
- When the theme picker cursor moves onto a custom theme that cannot be applied, the picker shows `Could not apply <name>` in place of its help line until the cursor moves to a theme that works. Before, the picker showed nothing, and it covered the failure toast until it closed.
- A custom theme or `theme.tcss` overlay that gives a Textual palette name, such as `$border`, `$foreground` or `$surface`, an invalid value is now refused. At startup the app falls back to carbon; in the picker the current theme stays and a toast reports the error. Before, the app started with the theme and exited when a dialog such as **New folder** opened.
- `Shift+S` reaches every source when two sources have the same pane title, such as an `aws` connection and the discovered profile it names. Before, the swap stopped on the second of the two.
- Pane titles, selector options, tooltips and the EMR application selector show bracketed names such as `[Draft]`, `[_old]`, `[$HOME]` and `[WIP v2]`. Before, these names did not show.
- After Help or the command palette has opened, each discovery refresh reads the connection files once. Before, each refresh read config.toml and both AWS shared files twice, on every cursor move.
- A failed source says "trying next" only when another source is tried next, and the local-fallback notice says how many sources were not tried. Before, a timeout, the time budget or the last source also said "trying next", and the notice said "all sources unavailable".
- Opening an S3 location with an empty key segment, such as `s3://bucket/a//b/`, opens that exact prefix. Before, it opened `a/b/`, and an empty pane counted as success.
- `Space` opens **History** and **Recovery** in the transfers box, as `Enter` does. Before, only `Enter` worked.
- `Esc` on a focused, closed Athena Workgroup, Catalog or Database selector stops the running query. Before, the selector took the key.
- Up and Down now move the row cursor in a Glue Iceberg metadata table that is taller than its pane. Before, they scrolled the table, so the keyboard could not select another snapshot.
- After `Enter` on an Athena drafts setting, the focus comes back to that button, or to the toggle when the button hides. Before, the focus was lost, so a second `Enter` did nothing and `Tab` started again from the navigation rail.
- Loading more databases or tables in the Glue comparison dialog after a table is fetched keeps that table's status. Before, the side read "Choose a database", or on failure "Refresh failed; showing previous fetch" (also in the copied summary), although the table had not changed.
- An SSO token cache whose `expiresAt` ends in `UTC` is now read. Before, the connection showed as errored and `aws-tui doctor` reported `unreadable_sso`.
- Toasts show the app's own credential guidance as written, for example "open the command palette and choose Retry active source credentials", "SSO session expired" and "refreshed and reconnected dev". Before, the redaction rule hid the word after "credentials" or "token", so toasts read "credentials [REDACTED] the command palette" or "SSO token [REDACTED]".
- `aws-tui doctor` next steps, the EMR cancel toast, and the S3, Glue, EMR, Athena and scoped overview error messages show their full wording. Before, the redaction rule replaced the word after "credential(s)" or "token" with [REDACTED], so users saw text such as "refresh credentials [REDACTED] a deliberate retry" or "AWS credentials [REDACTED]".
- Settings shows the full reason when it cannot save a connection with blank static keys, unsupported credentials or a shared keychain entry. Before, part of the reason showed as [REDACTED].
- The Athena export dialog now opens with **Export** turned off, the replacement switch hidden until a review, and no status from an earlier export. Before, **Export** looked available and the switch showed before anything was reviewed, pressing **Export** then did nothing, and the status of an earlier dialog, such as "Export cancelled before publication", could show again.
- A fatal crash prints only a redacted traceback, without frame locals, next to the redacted "aws-tui crashed." summary. Before, the terminal also showed Textual's traceback with frame locals and the raw error message, which could hold secrets. A stylesheet error still prints Textual's stylesheet report, which can show a CSS value from a custom theme or `theme.tcss`.
- Settings **Add connection** saves a new connection when another connection's keychain entry cannot be read. Before, the name check read every keychain secret, and Add failed with "Could not save …".
- An invalid configured AWS region, for example `us_east_1` or `eu-west-1` with a trailing space, shows "the configured AWS region is not valid" in Athena, Glue and EMR Serverless. Before, it showed "malformed Athena response", "Glue request failed" or "malformed EMR Serverless response".
- A rename that the provider refuses, or that names an existing entry, keeps the mark on the original entry. Before, the mark moved to the new name, so it could land on a file you had not marked, or disappear.
- When copy, delete or rename operations end close together, the refreshes of one pane keep its marks and cursor. Before, the second refresh lost the marks.
- A transfer history read, overwrite restore, history clear or recovery lookup that fails after it was cancelled no longer shows "Transfer history could not be saved.". Before, that warning stayed until a full **Clear history**, although these calls save no transfer record.
- **Copy details** in the transfer history dialog keeps the details scroll position and selection. Before, the details jumped back to the top.
- The Glue table comparison dialog shows the result of **Copy full summary** in its own status line. Before, the result went only to a toast that the dialog covered.
- Glue job runs in the ERROR or EXPIRED state show in the danger colour in every theme. Before, they showed as plain text, although the scoped overview counts them as failed.
- EMR Serverless credential recovery with the logs pane focused names the cause when the job-run detail read fails, for example access denied or network unreachable. Before, it reported a generic error, or success when the run had no log source.
- The EMR Serverless CloudWatch "buffer capped" notice goes away when a filter change makes all matching lines fit again. Before, it stayed after one **Show all**.
- Choosing the same EMR Serverless application again loads the selected run's detail at once. Before, a second choice during the first one's detail read left the detail loading for up to 30 seconds.
- Glue credential recovery restores a selected database, job, job run or crawler that is not on the first loaded page. Before, recovery failed with "Glue recovery … is unavailable".
- The Athena **History** and **Saved** tabs reload when a workgroup or catalog change stops early, for example on a catalog with no databases or a failed list or workgroup read, and when a context refresh finds the selected catalog or database gone. Before, the open tab showed "No query history" until you chose the tab again.
- An Athena query that finishes while its Stop request is in flight keeps its final state and results. Before, Cancel marked it CANCELLED and cleared its rows, a FAILED query also blocked export ("Athena query snapshot is invalid"), and a rejected late stop put an error next to the finished query.
- The S3 lifecycle merge recipe in the Connections guide now applies to a bucket that already has rules, and keeps the bucket's transition minimum object size. Before, the put rejected the `TransitionDefaultMinimumObjectSize` key that the get output carries, and the recipe stopped there.
- With `pane.switch_focus` mapped to another key, `Tab` in the Athena query controls reaches the **Reuse** button and leaves it again. Before, Tab skipped Reuse, and on Reuse it did nothing.
- A Glue or Athena page whose loading a rejected source change interrupted now finishes loading. Before, it could stay at "loading" until a manual refresh.
- An Athena `SHOW` or `DESCRIBE` result keeps a first row that equals the column name, for example `SHOW COLUMNS` on a table whose first column is named `field`. Before, that row was dropped as if it were a header.
- After a CloudWatch read fails and a later reload finds no log stream, the EMR logs pane no longer shows the old error as the reason.
- When a fatal error causes more errors while aws-tui closes, the crash summary and the dump path that aws-tui prints name the first error. Before, they named the last one.
- The transfers box, the Athena workgroup cutoff and the EMR logs status name byte sizes in binary units (KiB, MiB, GiB), which match their 1024-based values. Before, the transfers box showed `kB` and `MB`.
- A save of the SQL snippet library or the workspace library that was killed no longer leaves its stage file behind for good: on macOS and Linux, the next save removes stages whose writer has exited and that have been unmodified for an hour, so a live writer in another PID namespace keeps its stage. A save also flushes the folder, so the new file survives a crash.
- A view no longer stops repainting for good after a dialog that closed very quickly. A refresh queued while the dialog was open went to the dialog's screen, Textual dropped it when the dialog closed, and the view then waited for it forever. This could freeze the Athena results, a file pane, the Glue Iceberg view, the EMR log body, the Commands legend or the transfers box until restart. The legend then kept the commands of the previous service, and running transfers did not appear.
- After an Athena query fails while aws-tui polls its status, **Run** no longer can stay disabled. The page repainted just before the Run command had settled, and nothing repainted it again.
- A delete of more than 1,000 selected entries now says that delete batches support at most 1,000 entries. Before, the message named copy and move batches.
- Scrollbars now use the theme's colours everywhere: the track takes `$bg-elev` and the thumb `$text-dim`. Before, most scroll areas, such as the Help dialog, Settings and the Athena and Glue pages, showed Textual's own dark blue scrollbar, also in the light themes. The few dialogs that had theme scrollbars used `$rule-dim` for the thumb, which is invisible in gruvbox-dark.
- In **Find loaded entry** (`Ctrl+P`), Up and Down now move the result highlight while you type. Before, they did nothing until you moved the focus to the result list with `Tab`.
- `Shift+Up` and `Shift+Down` now select text in the Athena SQL editor and in text fields of dialogs. Before, the app took the keys to mark file rows, so you could not select lines with the keyboard.
- `Enter` in the Athena SQL editor now replaces the selected text with a new line, as the keybindings guide says. Before, it added the new line and kept the selected text.
- In **Settings**, turning connection protection on or off with `Enter` keeps the focus on the button, so a second `Enter` reverses it. Before, the focus was lost while the change was saved.
- An overwrite to a local folder that stopped halfway, for example after a power loss, no longer leaves the original only in a hidden `.aws-tui-backup-<id>` entry that nothing finds. The transfer journal records the backup before the original is moved, and the next start moves the backup back when the destination is missing. It never deletes or replaces an entry, and it acts only after the process that started the overwrite has exited (not on Windows). See the cookbook, section 4.4.
- An S3 rename no longer fails as a conflict when its copy succeeded but the response was lost, for example on a dropped connection. The SDK sent the copy again, the second copy found the first one, and the rename stopped with the source and a duplicate left behind. The rename now finishes when the destination has the ETag and size of its own copy.
- A move to a local folder deletes the source only after the new file is on the disk. Before, the app only flushed the file to the operating system, so a power loss soon after the move could leave an empty file and no source. Copies to a local folder are flushed in the same way. On macOS, the drive's own cache is flushed once for each published file or folder, not once for each file, so a folder copy stays fast.
- The Iceberg **Partitions** view now reads a partition value that contains a comma or a bracket, such as `Smith, John (Ltd.)`. Before, one such value failed the whole view with "invalid Iceberg metadata value".
- An arrow key in the command palette now moves only the highlight. Before, each press built all rows of the list again: with 120 commands, a press took about 50 ms of work, and now it takes about 10 ms.
- The NAME column of a file pane and the selector row of the Athena page now follow their width also when Textual sends them no resize event. This can happen on a busy machine, as it did for the EMR Serverless runs list. Before, the NAME column then kept a width that did not fit the pane, and the Athena selectors kept the layout of the previous window width.
- A copy of many files now shows its transfers quickly. Before, 300 queued transfers took about 15 seconds to appear in the transfers box. Each new transfer made the box check all its rows again, and each row listened to every message in the app. They now appear in about 2 seconds, and a progress update changes only its own row.
- The disabled **Themes** and **Keymap** sections of Settings now read "not available yet". Before, they read "coming in v0.9", also in version 0.9.0.
- **S3 object details** chosen from the command palette no longer refuses with "Select a focused S3 object to inspect its details" when the window was resized while the palette was open. Near the end of a long list, the resize shows the selected file in another row, and the app took that for a different selection.
- **Swap source** (`Shift+S`) and choosing an S3 source in the command palette now read the secrets of that source only. Before, each `Shift+S` read every keychain-stored secret, also when it switched to local, and each read can block the screen. A source whose secrets cannot be read now stops only the switch to it.
- The EMR Serverless runs list no longer stays in its wide layout, with every run name 0 cells wide, when it opens in a narrow window. This happened now and then on a busy machine: Textual sent the list no resize event, and the list chose its layout only from that event.
- Leaving the Athena or Glue page just as a dialog closes no longer crashes aws-tui with `NoMatches`. The focus restore after the dialog looked for a control that the page had already removed.
- After a dialog closes over the file panes, the navigation menu no longer takes the focus for a moment. A key pressed in that moment acted on the menu: for example, the command palette then listed no file-pane commands, and `/` did not open the filter.
- Every dialog now dims the screen behind it with the theme's own background, as the confirmation dialog and the command palette already did. Most dialogs, such as Help, S3 object details and the Athena dialogs, hid the app behind an opaque background, because the themes' `Screen` rule also matched them.
- **S3 object details** shows whole values as soon as the details load. Before, every value was cut to five characters, for example `Unava`, until you moved the cursor.
- One connection whose keychain entry cannot be read, for example because the keychain is locked, no longer stops aws-tui from using the others. Startup opened the setup screen instead of a healthy default AWS profile, and credential recovery, table handoffs and the boot fallback chain failed for an unrelated source. Each of these now reads only the credentials of the source that it uses. **Swap source** (`Shift+S`) skips a source whose credentials cannot be read and names it in a toast, and it reads the keychain off the screen's event loop.
- An EMR log filter that uses full case folding, such as `(?f).+ss`, now matches text where one letter folds to two, for example `ß`. Before, the regex library hung on such a search and the filter reported a timeout.
- A log message written with `exc_info=False` is now written to the log file. Before, the log formatter tried to format a traceback that did not exist and dropped the line.
- Four statements in the guides now match the app. The source picker shows no `(auto)` badge (`docs/connections.md` §3). The startup order states that `AWS_PROFILE` counts only when `AWS_DEFAULT_PROFILE` is unset or empty, and that a variable naming no known profile goes to the first connection (§3). Historical-version transfers, folder uploads and syncs save no History summary and do not appear in Recovery (`docs/cookbook.md` §4.1). The Peek tab's DuckDB hint is a `pip` command; the other install routes use their own command (`docs/install.md` §2).
- The diagram pictures in the guides and the wiki now use Fira Code, the font of the website diagrams. Before, their text used a font of the computer that drew them, so the documentation check on Linux failed against pictures drawn on macOS and the website could not be published.
- When the cache folder is reached through a symbolic link, aws-tui still refuses to start, but now names the folder and the link and says to replace the link with a real folder. Before, it printed only `ValueError: metadata directory must not traverse symlinks`, and nothing about the cause when started with `--connection`, `--profile`, `--region`, `--service` or `--location`.
- These dialogs now use the colours of the selected theme: file operations, the scoped overview, listing controls, recursive upload and sync, S3 versions and their destination, S3 object details, the workspace library and the Glue comparison. Before, they showed the same dark grey in every theme, and with a light theme their titles and labels were hard to read.
- Large folders no longer slow the file list down (#768). The pane now keeps row widgets only for the visible rows and a few rows around them, and reuses them as you scroll. Switching back to the terminal, changing the theme, switching panes and resizing no longer take longer as a folder grows. Refreshing a very large folder is still slow, because the app still creates one view model for each entry (#769). The scrollbar, zebra stripes, marks, tooltips and clicks work as before. **S3 object details** (`Ctrl+O`) also works after you scroll the selected file out of view.
- Moving the cursor in a file list no longer reads S3-compatible secrets. After the command palette had been opened once, each key press read every keychain-stored secret several times, and each read can block the screen. The palette now lists connections by name, kind and region only, and reads secrets only when you choose a source.
- A second copy or delete runs beside the one in progress. Before, it cancelled the running batch partway, including a folder upload or a version recovery. With nothing selected, it now also acts on the row under the cursor; the row of the running operation counted as the selection.
- The Athena editor keeps the focus after a local draft is restored. Sometimes the **Drafts** button took it back, so typing did nothing.
- An Athena restore, for example after a credential recovery, keeps the workgroup settings just read from AWS. Before, it put back the output location, scan limit and state saved earlier.
- Opening a table or the S3 results from Athena works after the selected workgroup was disabled or its description edited in AWS. Before, the app refused until the workgroups were refreshed, with a message about an Athena operation that was not running.
- An Athena page that restores its own earlier state keeps a failed read of the workgroup settings. Before, it put the saved settings back as current, so Run was allowed with settings that AWS had just refused to return.
- A transfer is no longer reported as "history could not be saved" when only the final directory flush fails, which some network file systems refuse every time (#776). The record was already on disk.
- A `--service glue` launch or a Glue credential recovery no longer fails when only the selected table's partitions or column statistics fail. Credential and network failures there still count; other failures show in those panes.
- A launch without `--connection` or `--profile` that cannot resolve the default connection says so. Before, the error named `--connection`, a flag the user had not passed.
- A Glue partitions page that loads after a failed one returns the pane from the error state to its rows.
- Leaving Settings while the connection policies load no longer closes the app.
- Leaving Settings while an S3-compatible connection or a protection change is being saved no longer leaves the app out of date. The change was saved, but the navigation menu, the open panes and the protection checks did not learn of it.
- The workspace library reports **Deleted.** or **Renamed.** after those actions instead of **Saved.**
- When a failure stops a copy, move or delete batch, the items that did not run now show the failure reason **interrupted** in History. Before, they showed **cancelled**, as if you had cancelled them.
- A transfer that completes after the system clock stepped back is recorded as completed. Before, its history record failed validation and Recovery listed it as interrupted.
- An Athena context refresh that reaches the 1,000-item list limit keeps the list and the current selection. Before, it showed the list as failed, and credential recovery reported a failure.
- Opening an Athena history result no longer switches to an empty results view when another load or a reset replaced the request first.
- A second **Load more** on an Athena workgroup, catalog or database list no longer clears the loading indicator while the first page is still loading.
- User theme names and picker tooltips that contain square brackets render literally. A theme file named `my[draft].tcss` showed as `my`, and a tooltip with `[/x]` could fail to render.
- Cancelling a service switch no longer aborts the new page's load silently. Quitting during an S3 location handoff no longer rebuilds the previous page and reads AWS.
- EMR Serverless credential recovery restores a selected job run that the state filter hides. Before, recovery paged through every run and then reported a failure.
- EMR Serverless credential recovery now names the cause when the applications or job runs cannot be read again: expired credentials, missing permission or an unreachable endpoint. Before, it showed only general advice. Glue recovery already named the cause.
- The read-only Athena SQL check also covers text inside a keyword of several words, such as `GROUP {# x #} BY`. sqlglot 30.32 and later hid that text from the check.
- The read-only Athena SQL check rejects text that reads differently when block comments nest. It also rejects dollar-quoted text, escape strings (`E'a'`), `{# #}` comments, and backticks outside `SHOW` and `DESCRIBE`. The Athena engines read these forms differently, so a write could pass as a query. For example, `/* /* */ DROP TABLE t -- */ DESCRIBE x` passed as `DESCRIBE x`. A reader that does not nest comments sees `DROP TABLE t` in it.
- Moving the pointer over the focused file pane no longer restyles the pane and every row on each move. Every built-in theme gave the focused pane a hover style through the dialog-button rules, so a large folder stopped responding while the pointer moved.
- Editing an S3-compatible connection whose keys come from `env:` or `aws-profile:` keeps that reference when the keys are unchanged. Before, any edit copied the resolved secret into the keychain, even an edit of the region alone. A later rotation in the environment or profile was then ignored.
- In a Delete or other danger confirmation, the visible choice follows the keyboard focus when Tab or a mouse press moves it, also after quick Tab or Shift+Tab presses. Before, the confirm button could have focus while the dialog showed no choice, so Enter ran the action.
- EMR Serverless log reads from S3 report S3's own errors correctly. An S3 `AccessDenied` showed an unknown source state instead of access denied, and a missing bucket or throttling was not told apart from other errors.
- The Scope and Format lists in the Athena export dialog work from the keyboard. Enter opens a list, the arrow keys move in it, and Enter chooses. Before, only a mouse could choose **Complete execution** or the JSON and original CSV formats.
- Pressing Enter on, or clicking, the selected EMR Serverless job run no longer clears its loaded logs or stops follow.
- An S3 folder that holds a key with an empty path component lists with a notice on Python 3.12 and 3.13, as on 3.11. The connection-protection wrapper hid the browse listing from the pane, so the folder failed to list.
- Log and crash-dump redaction no longer shows the second secret when two sensitive keys appear in whitespace form, as in `password aws_secret_access_key <value>`.
- Loading more Athena results while a page is still loading no longer appends the same page twice.
- Athena history no longer stays in the loading state when a refresh is cancelled, and a second load-more no longer clears the busy indicator while the first page is still loading.
- Athena draft edits made while the saved context was unresolved are saved when the context returns, without another keystroke.
- File sizes just below a unit boundary are labelled in the next unit in the file list and the entry details (1048575 bytes is 1.0 M).
- A failed multi-entry delete names the first failure's reason, so a refused entry is not reported without its cause.
- Shift+A from no selected EMR application moves backward to the last application, not the second-to-last.
- A cancelled EMR dashboard delivery no longer blocks the event loop.
- Missing-credentials guidance omits `--profile` when the connection has no profile.
- Athena results, tables, saved and prepared lists, and file listings no longer stay in the loading state after the load is cancelled.
- Glue Iceberg shutdown finishes draining when a metadata read fails while it is being cancelled.
- A Glue Iceberg snapshot stays selected after a retry when it is still on the page.
- An empty Glue comparison listing says there are no databases or tables.
- A connection change that still offers the selected service keeps that service selected.
- A save refused because the workspace library is busy says so, instead of doing nothing.
- Athena completion reports unavailable, not partial, when no referenced table's columns can be read.
- A second Athena saved-query load-more no longer clears the busy indicator while the first page is loading.
- The Athena database lookup reports a database failure as one.
- Opening an Athena result location whose execution read failed shows the failure's reason, not "no valid S3 result location".
- An Athena query whose submission the context gate retires no longer leaves the pane loading or reports a cancellation nobody requested.
- A bounded list refresh that overlaps a continuation keeps its own limit state, so the refreshed list is not shown as at its limit.
- Cancelling a file transfer whose history write then fails reports the cancellation, not a history write error.
- Opening an Athena result location works for an execution from another database in the same workgroup.
- EMR job run logs in follow mode keep events CloudWatch ingests up to five minutes after their timestamp; they were dropped after one minute.
- A transfer's final progress update keeps its source and destination, so a transfer that re-appears in the list keeps its direction.
- Command palette ranks a subsequence by its tightest match and a keyword by its best tier.
- Cancelling an EMR job run whose row the state filter hides says the run is hidden, not that nothing is selected.
- Deleting a connection while a save is pending no longer leaves the save form open and stuck; the save closes its form as it would otherwise.
- Saving an S3 connection no longer holds the settings panel while the keychain or config file is busy; the panel keeps handling input and the save finishes in the background.
- A Glue job, run, database, table or crawler list shows its rows again after a failed page is followed by a good one.
- Log and crash-dump redaction covers a credential nested inside an object under a sensitive key, such as a `SecretAccessKey` inside `Credentials`.
- Saving the configuration through a symlinked config file keeps the link and writes the file it points to.
- The read-only Athena SQL policy refuses table functions such as `system.query`, whose text runs at the source and was not checked.
- A conditional S3 create whose response was lost is no longer reported as a conflict when it is retried.
- A file or folder name containing a backslash is handled on macOS and Linux; only Windows treats a backslash as a separator.
- A transfer whose wall clock stepped back during the transfer keeps its history; the journal no longer treats the step as corruption.
- Choosing the table already selected in the Athena table picker changes nothing; it no longer asks to replace the query.
- A Glue Iceberg preview column whose name contains square brackets shows its name, instead of losing part of it or failing to render.
- Cancelling a service switch no longer leaves the navigation pointing at a service whose content was closed; the selection is cleared instead.
- Opening a Glue table whose listing failed reports the listing failure, not that the table is unavailable.
- A Glue Iceberg snapshot selected beyond the visible rows keeps its detail and time-travel control after a retry.
- An SSO session whose access token has expired but can be refreshed from its cached refresh token is no longer reported as expired.
- A malformed SSO token cache or a non-string connection kind is reported as a load or config error, not a crash.
- An Athena draft keeps saving after the system clock steps back, instead of every later save being refused.
- Saving over an existing SQL file keeps the file's permissions instead of making it owner-only.
- A Glue Iceberg partition page with a value containing an apostrophe, or an empty partition value, shows instead of failing as malformed.
- A transfer history fingerprint for an S3-compatible connection no longer contains the endpoint's user name or password; the fingerprints of endpoints with credentials in the URL change once.
- An HTTP client failure during an S3 or AWS operation is reported as a connection problem, not as an unexpected error.
- EMR job run logs are found for a log prefix that contains '#' or '?'; those characters were read as a fragment or query and the logs were missed.
- A valid JSON document too large to preview says so, instead of being reported as malformed or truncated.
- Cancelling a connection attempt during startup removes its "trying" notice instead of leaving it on screen.
- A file copy, move or delete that is cancelled by navigating away is recorded in the log and shown as cancelled, instead of ending silently.
- Cancelling a navigation whose recovered view is being discarded reports the cancellation instead of completing as if it had not been cancelled.
- When the Athena workgroup is unavailable for a Glue Iceberg view, its catalog and database are cleared with it, so workspace saves keep working.
- Cancelling a folder change no longer leaves the previous folder's files listed under the new path, where a delete would act on files that were not shown.
- Submitting an EMR job from the keyboard no longer freezes the app until AWS replies; Close and the rest of the input keep working.
- A confirmation dialog answers once, so a double activation no longer closes the screen beneath it.
- Renaming a marked file or folder keeps its mark under the new name.
- The EMR job runs list keeps its rows on screen during its periodic refresh instead of blanking to "loading…" every minute.
- Highlighting a watched scope that was removed in the overview no longer raises an error in the dialog.
- A saved SQL file and an exported result flush their directory entry after publication, so the new name survives a crash.
- The Athena editor's last keystrokes reach the drafts saved at quit: input closes and the current SQL is carried into the view model before the flush.
- A Glue job, database, table, crawler or saved query named like the placeholder row is selectable.
- The EMR new-job picker shows an application name with brackets literally in its tooltip.
- A credential retry with no open pane using the source now says so, instead of finishing with no message.
- Recovering an S3 version refuses a key with an empty or dot segment, which the browser cannot show.
- Unrooted local folder listings report permission denied when an entry cannot be read, instead of a raw error.
- Deleting a local folder that contains a read-only subfolder is refused before anything is removed.
- Preview of a text file whose 64 KiB cut splits a UTF-8 character shows the structured view instead of the raw fallback.
- Files named without an extension no longer receive CSV preview hints.
- A start response without a job run id says the job may have started and to check the run list before retrying.
- Glue column statistics keep the batches that succeeded when a later batch is throttled.
- The EMR log filter accepts the regex syntax its matcher uses, such as \p{Lu}, instead of refusing it.
- A rejected S3 upload reports that it was rejected even if a cancel was pending, and a failed multipart cleanup no longer hides a cancel.
- Quitting shows a notice that names a shutdown step that runs longer than three seconds, for example "Still saving the transfer history…"; the step itself is not cut short.
- Closing the new-job or clone form during a submission no longer abandons it: the job is reported when AWS answers.
- After restoring an Athena draft, focus returns to the editor even when the editor is briefly not focusable; it no longer stays on the drafts control.
- Seeded demo objects list, download, and preview at their declared sizes, not the 4 KiB stored pad.
- A SQL authoring message such as a format result no longer stays on the Athena status line after the editor text changes, so the query state shows.
- A config, SQL or export save that was killed mid-write leaves a staging file; on macOS and Linux, the next save of the same file removes it once its writer has exited and it has been unmodified for an hour.
- Sending Athena results to S3 is refused, with a notice, when the Athena page cannot be captured; it no longer starts a handoff without a rollback.
- A copy that reached its destination before its cancel took effect is recorded as completed in transfer history; the live row still shows cancelled.
- A folder whose S3 listing has a prefix with an empty path component lists its other entries and names the omitted prefix in a notice, instead of showing an error. Copy, move and delete still refuse such a tree.
- Byte sizes just below a unit boundary are labelled in the next unit (1048575 bytes is 1.0 MiB, not 1024.0 KiB).
- Athena SQL completion replaces only the token under the cursor, even when text is selected. Previously the whole selection was replaced.
- Opening an S3 location no longer crashes the application when restoring the previous Glue page fails. The failure is logged, and the handoff failure is reported.
- Switching an Athena page to a catalog that has no databases keeps its state when the page hands off to another service, instead of dropping it.
- Tab in Settings no longer stops on the titles of the disabled Themes and Keymap sections; it moves on to the navigation rail.
- Opening the S3 connection form to add a connection shows its required-field errors, as editing does.
- A sync row shows both the transfer error and the cleanup error when both occur, instead of only the cleanup error.
- Log and crash-dump redaction now covers a quoted `Authorization` value. Previously the credential after a quoted scheme could be printed.
- Log and crash-dump redaction now covers `Authorization` headers written without a delimiter (`Authorization Bearer <token>`), the `Token` scheme (`Authorization: token <PAT>`), and credential schemes after a non-bare key (`api_key: Bearer <token>`, `headers.Authorization: Bearer <token>`).
- A failed service-view content mount records its traceback in the application log, and a failure after its host was replaced is still logged.
- Log and crash-dump redaction no longer leaves the tail of a bracketed value visible, such as `password=[ab]SECRETTAIL`, and ignores brackets inside quoted values.
- A failure message and toast redact credentials from the provider's error text: delete, copy, move and file-mutation failures in the file manager, and save and delete failures in the S3 connections panel.
- A Glue column-statistics result that is partial says how many columns could not be loaded (a failed batch) or have no statistics (a successful response that omitted them), instead of showing the rows that succeeded as the whole set.
- An EMR submission that returns no job run id is reported as an unknown outcome, not as rejected settings, so the form says to check the run list.
- A failed EMR submission that the open form shows inline releases its view model when the form closes, and a submission still in flight keeps the app's active-work guard until it settles.
- EMR job run logs in follow mode keep following when a wide lag read hits the CloudWatch read limit. The lag window is read every 30 seconds, not every poll. A skipped lag read can miss events CloudWatch ingests late.
- A conditional S3 multipart upload retries its parts. Its create and its final publish are single attempts, because a retried create or publish can leave an orphaned upload or a false conflict.
- Doctor reports an SSO session whose access token has lapsed, but can be refreshed, as connected, which matches the app.
- A connection save that finishes after Edit has reopened the form no longer closes the Edit form or discards its edits.
- A credential retry refused because an operation is busy reports only the wait, not also that no pane uses the source. A retry that cannot be applied because the view changed under it says so, on every service, and a source that moved on stays silent.
- The Athena save message for a successful save describes the text it saved, and hides once the editor has changed. A refused save always shows its refusal.
- A provider switch whose listing is cancelled no longer keeps the previous provider's rows under the new provider.
- Saving through a symlinked config file no longer changes the mode of the directory the link points into.
- Stale SQL and export staging files are swept only when their names match the app's own staging names.
- A folder that you copy, move or download to a local disk now gets the normal folder permissions (0777 minus your umask) at every level. Before, every folder in the copied tree was owner-only (0700), so other users and groups lost access that the source folder gave them.
- Creating an S3 folder now sends one request, so a lost reply no longer shows a conflict for the folder that was just made. Before, the automatic retry got 412 Precondition Failed and the app reported a conflict.
- When you switch Athena to a database with more than 1,000 tables and the table you had open is not among the first 1,000, the table picker now stays usable and shows the list's limit notice. Before, the picker was disabled with "Athena table discovery did not complete" until a manual refresh.
- The EMR Serverless logs pane now says when a run's log locations are not known yet, and that r in the detail pane retries. Before, it showed "(press Enter to load logs)", and Enter and r did nothing.
- When the finished-transfer history passes 100 entries, the transfers list now removes the transfer that finished first. Before, it removed the earliest started, so a long transfer that finished last disappeared as soon as it finished.
- The EMR Serverless dashboard open and copy actions now work again after a request that ends at once, for example on a sign-in error. Before, the page stayed "busy" and refused every later dashboard request.
- Retrying credentials or editing an S3-compatible connection keeps the screen responsive while the keychain waits to be unlocked. Before, the read ran on the event loop and the app stopped repainting and taking keys until the prompt was answered.
- When the S3 retry after a local fallback fails, the notice names the source it tried. Before, it said "all sources unavailable" and replaced the startup notice that counted the sources not tried.
- When quit waits for a slow step, the notice says which step it waits for, for example "Still stopping the sign-in retry…". Before, it said "Still saving credential [REDACTED]…" for the credential retry.
- When the Settings view fails to mount, the toast says "Could not open Settings; try again". Before, it said "restored settings" while the error surface was shown.
- y, Q and V do nothing outside the Glue page. Before, they raised Glue advisories on the S3, Athena, EMR and Settings pages.
- S3 and local file names, EMR logs and job-run details, Athena results and the cell inspector, and Glue and Iceberg data show ESC, DEL and the other control characters as escapes such as `\x1b`. Before, these characters went to the terminal unchanged, so data could write hyperlinks, change colours or move the cursor.
- Control characters in a folder name, a connection name, a pane error, or the path tooltip now show as escapes. Before, they reached the terminal and could write links or move the cursor.
- The confirmation dialog shows control characters in its title, paths and text as escapes. Before, a crafted name in the first target could rewrite the dialog, so "Delete 3 items?" read "Delete 1 item?".
- Transfer rows, transfer history rows, the upload and sync review tables, and the name and move prompts show control characters in paths as escapes. Before, they reached the terminal.
- Toasts show control characters in a message or action as escapes. Before, an S3 key or file name in an error reached the terminal.
- The S3 object details title, EMR job run names, and the Athena query detail and status line show control characters as escapes. Before, they reached the terminal.
- A cancelled transfer is now dropped from the transfer list before one that finished later. Before, the transfer that finished later could be dropped first.
- File manager: a line feed in a folder name shows as `\n` in the rename and new-folder dialogs. Before, it added a line under the path, so a folder name could show a second conflict policy.
- The Athena file path tooltip, the S3 versions status line, version IDs and destination folder, and the upload and sync status line show control characters as escapes. Before, they reached the terminal.
- The crash dialog, the Glue and EMR Serverless error placeholders, and the EMR Serverless clone review show control characters as escapes. Before, an error or a source run's arguments reached the terminal unchanged.
- The upload and sync review status shows a line feed in a planning or comparison error as `\n`. Before, a local name with a line feed drew a forged status line.
- The Athena and Glue context pickers, the Iceberg Info dialog heading and plan tooltip, the Athena drafts manager and the Athena export review show control characters in names and paths as escapes. Before, ESC and C1 controls reached the terminal and a line feed drew a forged line.
- The crash summary on stderr shows control characters in the exception message as escapes, on one line. Before, an S3 key or file name with ESC wrote control sequences to the shell.
- The startup-failure message and the symlinked cache-folder advice on stderr show control characters in paths as escapes, on one line. Before, a path with ESC or a line feed wrote control sequences or a forged line to the shell.
- A credential retry on the EMR Serverless page reports a failed application-list read, also when no application is selected. Before, the retry reported a successful reconnect while ListApplications still failed.
- `r` on the EMR Serverless application picker or source header re-reads the application list, and a credential retry from there checks that read. Before, both refreshed the runs instead, which did nothing without an application.
- EMR Serverless run-list errors, log file chips and log placeholders show control characters as escapes. Before, an escape sequence in an error or a log key reached the terminal.
- When an EMR Serverless state filter hides every loaded run, the pane shows "(no runs match the filter)" and keeps the Load more row, and the safety-limit row counts all loaded runs. Before, the pane showed "(no runs)" with no Load more row, and the limit row counted only the shown runs.
- A click on an EMR Serverless run keeps focus on the runs pane, so PgDn loads the next page. Before, the click focused the scroll area and PgDn only scrolled.
- An EMR Serverless runs poll rebuilds the list only when its content changes. Before, each poll rebuilt the whole list two or three times, which stalled the screen for more than a second with 1,000 runs.
- In the Glue table comparison, a failed table fetch keeps its failure status and error when another page of databases or tables loads. Before, the side read "Choose a table" with no error while the failed table stayed selected.
- File pane rows keep the time in the Modified column when the listing scrolls. Before, the scrollbar was one cell wider than the column allows, so every row lost its HH:MM.
- When a draft check blocks Run, the Athena status line says "Run blocked · see Drafts", also while an authoring message such as "SQL file opened" is showing. Before, it said "Ready · read-only SQL" or kept the authoring message while Run was disabled.
- The Athena status line shows REQUEST FAILED after a status check fails, and INVALID QUERY after the read-only check refuses a Run. Before, it kept the last QUEUED or RUNNING state, or the earlier query's SUCCEEDED state and ID.
- A line feed in an Athena execution detail value (file path, state reason, error message) shows as `\n`. Before, it started a line that looked like another detail row.
- The Find dialog and the SQL choice list show control characters in file, column and snippet names as escapes. Before, they reached the terminal as written.
- A Glue job keeps its definition in the detail pane when its runs fail to load; the runs pane shows the error. Before, the error replaced the definition.
- Load more on a Glue Iceberg metadata tab keeps the cursor and scroll position. Before, the table went back to the first row.
- After an Athena export review is ready, the focus moves to Replace (existing file) or Edit. Before, no control had the focus, or Close had it, so Enter did nothing or closed the dialog.
- The palette and Help call Shift+Up and Shift+Down "Toggle mark and move up/down". Before, they said "Extend selection".
- In the Glue table comparison, Ctrl+R refreshes the side that has focus also after quick key presses. Before, a late focus event from a control that focus had already left could set the other side, so after Tab Tab, or Tab then Ctrl+2, the other table was refreshed.
- Enter on the EMR Serverless clone or New Spark job review text no longer submits; only the Submit button starts the job. Before, two Enters from a form field called StartJobRun.
- Saving an Athena SQL draft succeeds on file systems that refuse a folder flush. Before, the save reported a storage error, though the draft was on disk.
- S3 version history opens for a key that has many prefix neighbours, such as `a` beside `a0` to `a9999`. Before, the listing paged through the neighbours and failed with the bounded-entry error.
- AWS profiles with quoted or tab-separated names, such as `[profile "dev team"]`, are listed, checked by `doctor` and probed for SSO tokens as the AWS SDK reads them. Before, aws-tui listed names that would not open, missed valid ones and reported SSO sessions as missing.
- `aws-tui doctor` reads two config sections that name the same profile, such as `[profile dev]` and `[profile "dev"]`, as the AWS SDK does: the later one replaces the earlier one. Before, doctor merged their fields and could report credentials that the SDK does not find.
- An S3 rename keeps the object's storage class, encryption settings (KMS key and bucket key) and website redirect. Before, a rename of an object up to 5 GiB made a STANDARD object with only the bucket's default encryption.
- The Settings connection form refuses an endpoint host or a region that the AWS SDK refuses, such as `minio_local` or `us east 1`, and says why. Before, Save kept the connection, and every S3 call then failed with "Invalid endpoint" or an invalid-region error.
- In the Glue comparison, **More DBs** keeps the status of the chosen database's table listing, including a failed listing and its error. Before, the side went back to "Choose a database".
- In the Glue comparison, a successful retry after a failed **More DBs** page shows the table listing's own status again, or no error if it had none. Before, the failed page's error stayed, and a real table-listing error such as access denied was lost.
- New Spark job and the EMR Serverless dashboard work for real applications. Before, the service reported the type as "Spark" or "Hive", and both stayed disabled because they expected "SPARK" or "HIVE".
- An EMR Serverless job-run list no longer shows a page twice when a poll follows an interrupted page load. Before, the next load read that page again and listed its runs twice.
- The EMR Serverless New Spark job and Clone forms open with focus in the Name field. Before, focus went to the form's scroll area and typed text was lost.
- In the Glue table comparison, a failed More databases or More tables page keeps its error next to the side's own error until that listing loads a page. Before, a later page of either listing erased or replaced the error, and a failed page hid a failed fetch's error.
- Glue keeps a picker or control you focus while a Jobs or Crawlers tab loads for the first time. Before, the switch moved the focus back when the load finished and closed an open picker.
- The Iceberg Files tab no longer asks Athena for a `partition` column, which unpartitioned tables do not have in Athena's `$files` table. The column was never shown.
- Deleting an S3 folder refuses when a key below it has an empty path component, such as `daily//child`, as list, copy and move already do. Before, the delete removed keys that the pane never showed.
- Overwriting a file refuses when a folder replaced the destination file during the copy. Before, the copy backed up the folder and then deleted it.
- Historical S3 versions open on MinIO and Ceph. Before, millisecond listing times never matched the whole-second HEAD header, so every historical version was refused as changed.
- An AWS profile whose `region` is set in `~/.aws/credentials` shows and uses that region, as the AWS CLI and boto3 do. Before, aws-tui used only the config file region or the default region.
- An Original AWS CSV export of a client-side encrypted (CSE_KMS) result stops and tells you to choose normalized CSV or JSON. Before, it saved the encrypted bytes and said "Export saved".
- An Original AWS CSV export that is over the size limit, or whose result changed after the review, says why it failed, also in demo mode. Before, it said only "Export could not be completed".
- A wrong secret key or an expired signature on a JSON-protocol service (`InvalidSignatureException`) shows the sign-in guidance in Glue, Athena and EMR Serverless. Before, it showed a generic failure.
- The Athena results summary for a query that returns zero rows names the execution and says "no rows". Before, it said "No results loaded".
- Startup reads a stored source's keychain keys in the background, and the app draws its frame at once. Settings chosen during that read opens when the read ends. Before, a slow or locked keychain froze the whole app at launch.
- After a failed Save in the connection form, focus returns to the name field or to Save. Before, focus was lost, and Tab never went back into the form.
- While Refresh all or a workspace Save runs, focus moves to the scope list or to the name field. Before, the next Enter could press Remove scope, or Close, which cancelled the save.
- A click on a file pane's header or border also moves keyboard focus to that pane. Before, Space and `c` acted on the other pane.
- A refused historical download or recovery gives its reason in the version browser. Before, only a toast hidden behind the browser gave it.
- Open S3 location and Iceberg info are available only on the Glue Catalog view. Before, on Jobs or Crawlers, they acted on the hidden catalog table.
- An edit to the active S3-compatible connection in Settings applies when you return to S3, also on the retry after a local fallback. Before, S3 opened the connection as it was before the edit.
- Deleting the active S3-compatible connection in Settings stops S3 from opening it. Before, S3 rebuilt its panes from the deleted connection.
- Edit saves a connection whose name in config.toml has a space, a dot or another character that Add refuses. Before, the locked name failed validation and Save stayed disabled.
- Esc or Cancel on the Settings connection form returns focus to the Edit or Add control that opened it. Before, focus stayed on a hidden form field or went nowhere.
- A focused Edit or Delete chip in Settings shows its glyph. Before, a border filled the one-row chip and hid the glyph.
- Deleting the connection that is open in the Edit form closes the form. Before, the form stayed open and Save failed with "Could not save 'name': 'name'".
- Retry in the watched-scopes overview refreshes only the chosen scope. Before, a Retry during Refresh all canceled the other scopes, and they showed "Refresh canceled".
- Focus moves to the version list while Inspect old runs, and to the upload rows while an upload runs. Before, focus went to Close, and the next Enter closed the browser or hid the upload review.
- Open in editor on the Athena Saved view puts focus in the SQL editor. Before, focus went to the navigation rail.
- The active S3 log file chip in the EMR Serverless logs pane scrolls into view. Before, a file past the right edge stayed hidden.
- Iceberg metadata reads at 80 columns, and at 80x24 the table detail area scrolls, so you can bring the Iceberg view and its plan into view and read. A refused read says "Not read: plan not visible" and offers Retry. Before, the plan text was wider than the footer, at 80x24 the view was out of reach below the table detail, every read was refused, and the tab looked empty with no Retry.
- At 80x24, Tab onto an Iceberg tab scrolls the whole Iceberg view into the table detail area, so Enter reads the metadata. Before, the tab was centred, the last line of the plan stayed below the area, and the read was refused ("Not read: plan not visible").
- At 80x24, the table detail border shows "↓ Iceberg metadata" while the Iceberg view is below it. Before, nothing showed that the view was there.


## [0.9.0] - 2026-11-12

As of local source preparation on 2026-11-12, package publication remains pending and Git installation is supported until a published channel is confirmed.

Glue, Athena, and Iceberg integration are minor-version feature work in 0.9.0.
This release combines development since 0.7.0, including the unpublished 0.8 staging period (`cd2c9e8`).
The PyPI project-name request is tracked in [pypi/support#11264](https://github.com/pypi/support/issues/11264); account control and publisher setup still require verification.

### Added

- **EMR Serverless browser and job forms.** Browse applications and run details, read bounded S3 logs, and review a new Spark job or clone an existing run. Submission is explicit and requires AWS permissions.

- **Settings, themes and file selection.** Manage S3-compatible connections, preview themes before committing, and customize handled keybindings. Multi-select, local filtering, loaded-entry find, reviewed moves and folder creation are available from the file manager.

- **CloudWatch logs and follow.** EMR Serverless can discover and read the selected run's CloudWatch streams alongside its S3 logs. Explicit follow polls bounded intervals; stop, source changes and failures stop following. Reader permissions and retained-data limits are documented in the [EMR guide](https://github.com/thekaveh/aws-tui/blob/main/docs/services/emr-serverless.md#21-cloudwatch-source-and-loaded-data). Log writer permissions remain separate.

- **Local SQL drafts.** Opt-in Athena draft persistence stores plaintext SQL locally; it defaults off and is unavailable in demo mode. Recovery validates the exact original context, confirms replacement of modified SQL and never executes it. Pending or failed saves are not guaranteed recoverable. Verify the AWS account behind a same-name profile before running recovered SQL.

- **Athena result-cell controls.** Inspect complete values, copy cells or rows as JSON, filter loaded rows and sort one column. These transient controls neither rerun SQL nor fetch missing pages. Sorting is lexical, with null last; the 10,000-row ceiling can leave unfetched results.

- **Reviewed Athena result export.** Export the loaded view or complete execution as normalized CSV/JSON without rerunning SQL. Copy eligible original customer-S3 CSV artifacts with the required S3/KMS access. Review scope and destination first; byte, row, request and time limits bound export. Changed results or exceeded limits prevent incomplete publication; see the [export rules](https://github.com/thekaveh/aws-tui/blob/main/docs/services/athena.md#51-export-results-to-a-local-file).

- **Glue table comparison.** Choose two tables independently across configured AWS sources and refresh either side. Reports show field differences and observation provenance, redact parameter values and preserve failure states. Differences do not establish runtime compatibility or grant access.

- **Session launch selectors.** `--connection` or `--profile` selects an exact source; the two flags are mutually exclusive. `--region`, `--service` and `--location` select session context without saving configuration. A location implies S3. Startup validates source/service compatibility and never copies, deletes, uploads, executes SQL or starts jobs. Selectors conflict with demo mode and `doctor`; see the [launch recipe](https://github.com/thekaveh/aws-tui/blob/main/docs/cookbook.md#18-open-a-source-service-or-directory-from-the-cli).

- **Structured Quick Look.** Preview CSV, JSON, JSONL/NDJSON and Parquet files alongside raw text. The raw prefix is limited to 64 KiB; structured reads share a 32-request, 8 MiB budget. Samples do not establish full-file coverage. Unicode JSON strings retain their values; malformed or unsupported content receives bounded fallback or failure guidance.

- **Athena query console.** An AWS-only service provides Query, History, Results and Saved views with workgroup/catalog/database context. Single-statement read-only validation fails closed before submission. Cancellation remains app-owned; history and saved-query inspection do not execute SQL.

- **Athena SQL authoring.** Context-scoped completion, formatting, local SQL files and plaintext snippets preserve execution as an explicit separate action. Opening or replacing modified SQL requires confirmation. Local-file and collection limits are documented in the [Athena guide](https://github.com/thekaveh/aws-tui/blob/main/docs/services/athena.md#2-author-sql-and-use-local-files).

- **Scoped work overview.** Explicit session watches show bounded, manually refreshed read-only AWS status and exact existing-detail navigation. Per-source failures remain visible. Session transfers retain the existing 100-finished-entry limit; opening a detail never starts its operation.

- **Navigation workspaces and bookmarks.** Named local records save allowlisted navigation intent and revalidate current sources/resources before opening. They exclude SQL, credentials, results and running operations.

- **Reviewed S3 uploads and sync.** Recursive local-folder uploads and one-way local-to-S3 sync offer explicit per-object decisions, bounded concurrency, conditional publication and fresh retry reviews. Sync compares full-byte SHA-256 values and never prunes remote objects. Cancellation preserves successfully published objects; ambiguous outcomes require inspection. Batches are not atomic; see the [upload and sync limits](https://github.com/thekaveh/aws-tui/blob/main/docs/services/s3.md#5-file-operations).

- **S3 object properties and versions.** Inspect current metadata, tags, encryption and reported checksums on demand. Browse an exact key's retained versions, including deleted current objects. Download a selected version or recover supported content, metadata and tags to a different new key. Existing destinations are refused; published recovery keys survive cancellation.

- **Transfer History / Recovery.** The 100 newest safe summaries survive restart. Interrupted records preserve unknown outcomes; explicit retries revalidate endpoints and require fresh conflict decisions. Clearing history removes owned metadata only. Automatic replay and multipart resume remain unavailable.

- **Integrated Glue, Athena and Iceberg.** Read-only Glue browsing covers Catalog, Jobs and Crawlers; inspect bounded Iceberg metadata and compare snapshots. Explain reports identify observations and unknown coverage without predicting retention or compatibility. Exact-source table/snapshot handoffs prefill quoted Athena `SELECT … LIMIT 5` SQL without execution. Successful customer-S3 query artifacts can open in S3; Athena managed results have no such artifact.

- **Local Iceberg row preview with DuckDB (Peek).** One optional-extra path reads the selected Iceberg snapshot directly from S3 without Athena execution or workgroup/output setup. It requires an AWS profile, source permissions, applicable KMS access and reachable credential endpoints. Extensions need network access unless cached. Row limits do not bound S3 requests, bytes or charges; retries and load-more rescan. Metadata tabs can still execute Athena. Use the [source-install instructions](https://github.com/thekaveh/aws-tui/blob/main/docs/install.md#2-optional-extras); Peek is unavailable for S3-compatible connections.

- **EMR run cancellation.** Confirm cancellation of one selected active run. Acknowledgement means requested; existing polling observes the actual state. Clone retries reuse one form-intent token to avoid duplicate submissions.

- **Diagnostics and connection setup.** `aws-tui doctor`, JSON output and an explicit named-source probe explain local setup failures. In-session connection setup (#243) supports Save and open and Retry discovery. Setup leaves AWS config and credentials files unchanged. Unavailable keychains preserve actionable recovery; late saves do not switch the screen.

- **Demo mode.** Seeded in-memory S3, EMR, Glue and Athena providers offer isolated synthetic journeys without AWS calls. Explicit local SQL-file and snippet operations still use the real local filesystem.

### Changed

- **License and native paths.** The current project uses Apache License 2.0 with NOTICE attribution. Configuration and cache locations follow the OS; existing legacy XDG directories retain precedence.

- **Contextual commands and keybindings.** The command palette includes current service actions and dynamic connection/service entries. Per-theme dynamic entries and consolidation with Textual's built-in palette remain deferred. Handled keybinding overrides apply to the live map; handlerless actions stay unbound.

- **Navigation and selectors.** Service-context and EMR application pickers overlay without resizing adjacent panes. The compact command row exposes overflow and complete tooltips. Table handoffs share one action path and preserve exact source identity. Failed source changes retain outgoing SQL, draft provenance and context; stale replies cannot overwrite newer choices.

- **File browsing.** Loaded-entry filtering and sorting stay local to the bounded listing. `p` and `P` copy entry and pane paths; truncated names and values remain inspectable. File operations require a focused, ready pane; changed confirmations expire visibly.

- **Runtime compatibility.** Require VMx 3.23 or later below 4 and pin Textual to 8.2.8 for the isolated compatibility adapters. Python support remains 3.11–3.13; ReactiveX 4.x and 5.x are supported. See [Supported Platforms](https://github.com/thekaveh/aws-tui/blob/main/docs/platforms.md) for actual coverage.

### Fixed

- **Glue-to-Athena navigation.** The bottom Athena command preserves the selected table during normal application startup. Database and catalog changes select an available table and update its starter query. Replacing modified SQL still requires confirmation; selection never executes SQL automatically.

- **Athena execution and recovery.** Exact catalog/database context accompanies generated SQL. Run stays disabled during resolution. Queries remain stoppable after polling errors; failed Stop preserves ownership and prevents replacement. Metadata refresh retains valid choices and scoped failures.

- **Storage integrity.** Overwrite and deletion clean up owned staging safely, protect concurrent replacements and report uncertain publication outcomes. Reviewed moves refuse source/destination aliases before mutation. For S3 directories, existing-prefix merges remain distinct from refused whole-tree replacement and absent-tree publication; partial outcomes are explicit.

- **Lifecycle and bounded reads.** Service changes and shutdown drain owned transfers, queries, preview workers and clients before disposal. One shared 90-second budget bounds automatic startup attempts. Pagination rejects malformed/repeated tokens; gzip and preview reads enforce byte/line bounds. Refresh and cancellation cannot publish retired results into a new target.

- **Credentials and diagnostics.** AWS profile precedence follows botocore. Non-SSO credential chains reach validation. Keychain updates preserve the active configuration on failure. Provider errors, endpoints and diagnostics redact secrets; recovered failures reach durable logs without raw service data.

- **Terminal interaction.** Partial bracketed-paste recovery, resize handling, tooltip/mouse cleanup and modal focus routing prevent hidden-page input. Clipboard status distinguishes native helper success, failure and unacknowledged terminal delivery. Helpers run outside the UI thread.

- **Keyboard access and legibility.** EMR selected rows and theme choices remain visible while scrolling. Compact run details and transfer controls remain reachable. Settings and service focus rings support reverse traversal. Theme striping, muted text and documentation accents meet their checked contrast bounds.

### Documentation

- Task-ordered S3 and Athena guides preserve safety conditions and old fragments. Architecture figures include CloudWatch and optional DuckDB routes, with source permissions and network boundaries. Setup, S3Mock, directory-copy, preview-cost and future Homebrew recipes describe their actual prerequisites.

### Build

- Dependency and tooling updates include patched uv/pip trust stores and security fixes for locked libraries. The S3-compatible harness uses digest-pinned Adobe S3Mock. VMx, Textual, package-payload and dependency-floor checks retain their explicit compatibility contracts.

- Release tooling checks wheel/sdist contents and locked dependency inputs. Homebrew publication remains gated until its tap is enabled. No package, registry, website or workflow publication is implied by these local changes.

### Current limits and deferrals

- Automatic transfer replay and multipart resume remain unavailable. Use bucket lifecycle policy for abandoned multipart uploads.
- Per-theme dynamic palette entries and DuckDB 2 support remain deferred. The optional DuckDB extra retains its 1.x contract.
- Native Windows directory publication remains unresolved ([#234](https://github.com/thekaveh/aws-tui/issues/234)); required Windows settings stress evidence is still missing ([#274](https://github.com/thekaveh/aws-tui/issues/274)).
- Unhandled fatal errors write a crash report and exit; they do not open the optional in-app crash-choice dialog.

The complete [unpublished 0.8 development history](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/notes/2026-11-12-unpublished-0.8-development-history.md) preserves the original Pending section, including superseded claims.

Detailed pre-curation implementation notes are retained in the [dated maintainer record](https://github.com/thekaveh/aws-tui/blob/main/docs/superpowers/notes/2026-10-22-unreleased-implementation-history.md).

## [0.7.0] - 2026-06-14

### Added

- **Crash modal + unhandled-exception capture (M6 T1).** Top-level
  Textual `App._handle_exception` override writes a dump to
  `~/.cache/aws-tui/crash/<ts>.txt` containing the full traceback,
  up to the last 1000 lines of the JSON log, and up to the last 100
  user actions (ring buffer on the `App`). The composition root
  hands the resulting `CrashReport` to a `CrashVM` facade whose async
  `ask()` resolves to `CrashChoice.CONTINUE / VIEW_TRACE / QUIT`.
  `CrashModal` widget renders the short trace + dump path + three
  buttons; the `continue` button is disabled when the last user
  action was not in the read-only allowlist
  (`SAFE_CONTINUE_ACTIONS`) per spec §7.10. `main()` re-raises the
  original exception after the app has torn down so stack traces
  aren't swallowed silently. Snapshot tests across all four themes.
- **Transfer-journal resume modal (M6 T2).** `ResumeVM` holds the
  unfinished `TransferJournalEntry` rows surfaced by
  `TransferJournal.find_unfinished()` on startup; async `ask()`
  returns `ResumeAction.RESUME_ALL / ABORT_ALL / DECIDE_EACH /
  KEEP_FOR_LATER`. `ResumeModal` renders one row per entry with
  the spec §7.6 summary format. `composition.apply_resume_decision`
  routes `ABORT_ALL` through `AwsSession.client("s3")` to call
  `AbortMultipartUpload` per `upload_id`, marks the journal
  aborted, and purges the file. `DECIDE_EACH` folds to
  `KEEP_FOR_LATER` per plan §M6 T2. Snapshot tests per theme.
- **First-run flow (M6 T3).** `FirstRunVM` async facade with three
  actions (`ADD_AWS / ADD_S3_COMPAT / SKIP`). `FirstRunModal`
  welcome screen with three buttons; companion `S3CompatFormModal`
  collects the five fields needed for an s3-compatible connection
  (secret rendered with `password=True`). `composition`-level
  helpers: `needs_first_run` (true when both config + AWS
  auto-discovery are empty per spec §6.4 Flow 5),
  `run_aws_configure_sso` (blocking subprocess to `aws configure
  sso`), `add_s3_compat_connection` (writes a `static`-credentials
  entry to `ConfigStore`). Snapshot tests per theme.

### Documentation (M6 T4)

- README polished with the full features list, install +
  development-workflow recipes, quickstart (including the first-run
  modal walkthrough), and a file-locations table.
- Every `docs/*.md` page rewritten or substantially expanded:
  - `architecture.md` — five-layer breakdown, composition-root
    responsibilities, messaging + lifecycle, testing-pyramid totals,
    where-to-start reading order.
  - `keybindings.md` — full action-id table, customization via
    `[keybindings]` with fallback lists and disable-by-empty-list.
  - `theming.md` — built-in matrix, loader stacking rules,
    Carbon palette tokens, snapshot-test note.
  - `connections.md` — TOML schema with three real connections,
    credential-source preference order, auto-discovery + SSO cache
    probe semantics, vendor-quirk checklist, MPU lifecycle rule.
  - `adding-a-service.md` — Service protocol template,
    EC2Service pattern, layer-rule cheat sheet for service modules.
- `docs/cookbook.md` (new) — four end-to-end recipes: connect to a
  local MinIO (with macOS Keychain), switch theme on the fly,
  customize a keybinding, resume after a crash.
- `docs/recording-todo.md` (new) — explicit list of six
  asciinema / PNG artifacts the maintainer needs to record manually
  (a subagent cannot drive a real terminal), with copy-pasteable
  recipes and embed locations.

### Testing

- **Unit tier (+49 tests).** `tests/unit/vm/chrome/test_crash.py`,
  `test_resume.py`, `test_first_run.py` (VMs);
  `tests/unit/ui/test_crash_modal.py`, `test_resume_modal.py`,
  `test_first_run_modal.py` (widgets);
  `tests/unit/infra/test_crash_dump.py` (infra);
  `tests/unit/test_composition_resume.py`,
  `test_composition_first_run.py` (composition helpers).
- **Snapshot tier (+12 goldens).** 3 new modals (crash, resume,
  first-run) × 4 themes, all pinned to (120, 40).

### Watch-outs captured

- Textual's `App._handle_exception` is sync + fatal, so we write
  the dump there and re-raise from `main()` rather than try to push
  the crash modal from inside the failing render path. The CrashVM
  / CrashModal pair is still in the public composition for tests and
  future recovery flows; an explicit `App.show_crash_modal(report)`
  method drives the modal when the runtime is still healthy.
- `DECIDE_EACH` and `RESUME_ALL` on the resume modal are recorded
  as no-ops in v0.7.0: per-entry sub-modal + TransferVM resume
  scaffolding lands in a follow-up. Journals stay on disk so users
  don't lose state.

## [0.6.0] - 2026-06-14

### Added

- **UI layer (M5).** Full Textual widget tree binding to the M3 + M4
  VM hierarchy:
  - `ui/actions.py` — `ActionRegistry` mapping action id ->
    callable (sync or async).
  - `ui/bindings.py` — `BindingResolver` bridging `KeymapStore` to
    Textual's `Binding` list with dotted action ids translated to
    Textual action method names.
  - `ui/widgets/_subscriber.py` — `HubSubscriberMixin` that
    subscribes a widget to its VM's hub messages and dispatches
    `PropertyChangedMessage` filtered by `sender_object`.
  - Chrome widgets: `StatusBar`, `HintLegend`, `ToastStack` + `Toast`,
    `ServicesMenu` + `ServiceItemView`. Each constructor takes the
    bound VM + hub; CSS classes mirror VM flags so themes can tint
    selectively.
  - File-manager widgets: `Pane` (Breadcrumb + ColumnHeader + body
    + footer; entry rows with `-selected` / `-marked` / `-dir`
    classes; placeholder body for each `PaneState`) and `DualPane`
    (horizontal split with `-focused` class swap).
  - Overlay screens: `CommandPalette` (ModalScreen), `ConfirmModal`
    (ModalScreen with `-danger` class), `QuickLook` (ModalScreen
    streaming up-to-64KB), `TransfersTray` (rebuilds rows on every
    `transfers` property change).
- **Themes.** All four built-in `.tcss` files filled per spec §4.5:
  - Carbon (default) — near-monochrome, ice-blue accent, three-tier
    text hierarchy.
  - Voidline — neon cyan + magenta on near-black with double-line
    borders.
  - Lattice — mint-teal + lavender on deep teal with round borders.
  - Amber CRT — retro phosphor, single-color accent with thick
    borders.
  Each theme defines 14 palette tokens and styles every common
  widget class. `ThemeStore.load(name)` keeps working unchanged.
- **App composition root.**
  - `src/aws_tui/composition.py` — `AppContext` + `build_app_context`
    wire infra (`ConfigStore`, `LogSink`, `KeymapStore`, `ThemeStore`,
    `ConnectionResolver`, `AwsSession`, `TransferJournal`),
    `ServiceRegistry` with `S3Service` registered, `RootVM`, plus
    the four overlay VMs (`CommandPaletteVM`, `ConfirmationVM`,
    `QuickLookVM`, `TransfersVM`) + the shared `MessageHub` and
    dispatcher.
  - `src/aws_tui/app.py` — real composition root replacing the M0
    hello-world. Constructs the VM tree in `on_mount`, applies the
    theme via `stylesheet.add_source`, mounts the chrome + content
    host, and runs a graceful shutdown sequence (cancel transfers,
    close aioboto3 clients, flush log sink, dispose VMs).

### Testing

- **Unit tier (+47 tests).** New `tests/unit/ui/` suite covers
  `ActionRegistry`, `BindingResolver`, themes parsing, and smoke
  tests for every chrome + file-manager + overlay widget driven
  through `App.run_test()` Pilot.
- **Snapshot tier (32 goldens).** New `tests/snapshot/` runs
  `pytest-textual-snapshot` against full-app harnesses for main
  screen + 4 modal screens x 4 themes plus pane-state placeholders.
  Pinned to `(120, 40)` terminal and Python 3.12 / Ubuntu only.
- **E2E tier (5 journeys).** `tests/e2e/test_journeys.py` covers
  silent SSO, copy across panes, connection switch orchestration,
  resume-from-journal scan, and delete cancel spy.

### Layer rules

- Composition root (`composition.py`) and Textual app (`app.py`)
  live at the top of `src/aws_tui/` (not under any of the five
  layer dirs), so `scripts/check-layers.sh` does not need to be
  exempted — it only walks the five layer folders.

### Watch-outs captured

- `_context` attribute name on an `App` subclass collides with
  Textual's internal `App._context`; rename to e.g. `_app_ctx`.
- `_shutdown` method name on an `App` subclass collides with
  Textual's `App._shutdown` lifecycle hook; rename to e.g.
  `_aws_tui_shutdown`.
- Snapshot `.raw` files are excluded from the `end-of-file-fixer`
  and `trailing-whitespace` pre-commit hooks since they're
  byte-exact match targets.

### CI

- New `snapshot` job (ubuntu-22.04 / py3.12) running
  `tests/snapshot`.
- New `e2e` job (ubuntu-22.04 / py3.12) running `tests/e2e`.

## [0.5.0] - 2026-06-14

### Added

- **VM file-manager layer (M4).** First-class dual-pane Norton Commander
  viewmodels under `src/aws_tui/vm/file_manager/`, all wrapping VMx
  primitives via the facade pattern and free of Textual / boto3 / aws_tui.ui
  imports:
  - `vm/file_manager/entry_vm.py` — `EntryVM` facade over a
    `ComponentVMOf[EntryState]` with `toggle_select_command` and
    `toggle_mark_command` plus `set_selected` / `set_marked` setters used
    by `PaneVM` to drive cursor moves and select-all batches.
  - `vm/file_manager/pane_vm.py` — `PaneVM` facade over a
    `CompositeVM<EntryVM-inner>` with reactive `PaneViewModel` projection
    (breadcrumb, state, cursor, filter, summary). Async `setup()` /
    `navigate_to(path)` / `refresh()` re-run `provider.list()`; sync
    LOADING → IDLE/error state transitions around the awaitable work.
    Provider errors map per spec §7.7: `NotFoundError` at root → `EMPTY`,
    `PermissionDeniedError` → `FORBIDDEN`, `ProviderUnreachableError` →
    `UNREACHABLE`, other `ProviderError` → `ERROR` with `error_text`.
    `set_auth_required()` is the externally-driven `AUTH_REQUIRED`
    transition `RootVM` will invoke after observing
    `AuthExpiredMessage`. Commands cover open/ascend/refresh, cursor
    moves, multi-select (`toggle_select` enters multi-select mode if not
    already), `enter_multiselect`, `exit_multiselect`, `select_all`,
    `clear_selection`, `set_filter`. Async ops also expose
    `delete_marked`, `make_directory`, `rename_cursor`.
  - `vm/file_manager/dual_pane_vm.py` — `DualPaneVM` holding two
    `PaneVM`s + a `TransferJournal`. `copy_across` / `move_across` route
    through `domain.CrossFsCopy` / `CrossFsMove`, bridging per-chunk
    `TransferProgress` callbacks to `TransferProgressMessage` envelopes
    on the hub so `TransfersVM` and the chrome status bar can render
    aggregate progress. `switch_focus_command` toggles the focused pane;
    relay commands signal `*_requested` property-changed messages, the
    async methods do the actual work.
  - `vm/file_manager/transfer_vm.py` + `transfers_vm.py` — `TransferVM`
    facade over `ComponentVMOf[TransferModel]` with cancel/retry relay
    commands gated on state; `TransfersVM` holds a `CompositeVM` of inner
    VMs plus a subscription to `TransferProgressMessage` on the hub.
    Unknown transfer ids auto-register as placeholders so progress
    messages from direct `CrossFsCopy` callers don't get dropped. Exposes
    `active` / `finished` derived collections, `active_count`, and
    `total_bytes_done` / `total_bytes_total` totals the status bar
    consumes. `cancel_all_command` flips every active / pending transfer
    to `CANCELLED`.
- **First concrete service: S3.** `src/aws_tui/services/s3/service.py`
  implements the `Service` protocol from `vm.services_protocol`. The
  `supports()` predicate accepts both `aws` and `s3-compatible`
  connection kinds; `build_vm(connection)` composes a fresh
  `DualPaneVM(left=PaneVM(S3FS), right=PaneVM(LocalFS))` each call. An
  optional `s3_fs_factory` test hook replaces the real `S3FS` with an
  `InMemoryFS` for unit-level integration tests so no AWS calls leak
  out. `bind_hub(hub)` late-wires the `RootVM` `MessageHub` since the
  service is registered before `RootVM` has a hub.

### Testing

- **PaneVM capability contracts.** Hand-rolled selectable / filterable /
  pageable contract suite at
  `tests/unit/vm/file_manager/test_pane_vm_contracts.py` — VMx doesn't
  ship a Python `vmx.testing.conformance` package; this is the
  equivalent that pins the invariants any future PaneVM refactor must
  uphold.
- **M4 integration test.** `tests/unit/vm/file_manager/test_m4_integration.py`
  composes the full stack (RootVM ← ServiceRegistry ← S3Service) and
  drives switch_connection → switch_service('s3'), asserting a real
  `DualPaneVM` lands in `ContentHostVM.current` and is properly
  disposed on subsequent service / connection swaps.

## [0.4.0] - 2026-06-14

### Added

- **VM shell layer (M3).** Full application shell under `src/aws_tui/vm/`,
  all VMx-backed and free of Textual / boto3 imports:
  - `vm/messages.py` — six immutable hub message envelopes
    (`ConnectionChangedMessage`, `ThemeChangedMessage`,
    `AuthExpiredMessage`, `TransferProgressMessage`,
    `KeymapChangedMessage`, `FocusChangedMessage`) that satisfy VMx's
    `Message` protocol via `sender_name` + `sender_object`.
  - `vm/chrome/toast_vm.py` + `toast_stack_vm.py` — single-toast facade
    + stack with asyncio auto-dismiss timers for non-sticky toasts;
    dispose cancels all pending timers.
  - `vm/chrome/status_bar_vm.py` — reactive top-row status strip with
    derived `connection_label`, `region`, `auth_indicator`, and
    humanized `transfers_summary`; subscribes to
    `ConnectionChangedMessage` + `TransferProgressMessage` on the hub.
  - `vm/chrome/hint_legend_vm.py` — context-sensitive bottom chip row;
    swaps action chips on `FocusChangedMessage`, re-resolves through
    `KeymapStore` on `KeymapChangedMessage`, surfaces always-visible
    `: cmd` and `? help` fallbacks.
  - `vm/chrome/command_palette_vm.py` — fuzzy-filterable palette with
    a subsequence-span scorer (label substring > tight subsequence >
    keyword), Open/Close/Move/ExecuteSelected commands, and async
    palette-action support.
  - `vm/chrome/confirm_vm.py` — async `ask(request) -> bool` shim
    backed by an `asyncio.Future` (deliberately not
    `vmx.notifications` — the latter's notification-hub indirection is
    overkill for a single-modal use case).
  - `vm/chrome/quick_look_vm.py` — modal preview with Open/Close,
    bounded `scroll_offset`, and `find_query`; the body stream
    (`AsyncIterator[bytes]`) lives on `QuickLookContent` so file-I/O
    stays in the view layer.
  - `vm/services_protocol.py` — `Service` Protocol +
    `ServiceDescriptor` + `ServiceRegistry` + `ServiceNotFound`.
    Lives in `vm/` (not `services/`) so the VM layer can reach the
    protocol without violating the layer-rule check.
  - `vm/services_menu_vm.py` — left-rail service picker; filters the
    registry by `Service.supports(connection)` and reactively
    rebuilds on `ConnectionChangedMessage`.
  - `vm/content_host_vm.py` — child-swap host; `set_content(vm,
    service_id)` synchronously disposes the previous content via
    VMx's depth-first cascade and constructs the new one. Re-setting
    the same `service_id` is a no-op per spec §5.4.
  - `vm/chrome/chrome_vm.py` — facade aggregate of HintLegendVM +
    StatusBarVM + ToastStackVM.
  - `vm/root_vm.py` — top of the tree. Owns the `MessageHub` for the
    session, the three child aggregates, and the orchestration
    surface (`switch_connection_with`, `switch_service`,
    `switch_theme`, `focus`, `shutdown`).
- **VMx familiarization cheatsheet** at
  `docs/superpowers/notes/2026-06-14-vmx-python-cheatsheet.md` captures
  the actual VMx Python API, the builder-pattern requirement, and the
  facade pattern aws-tui adopts for every VM.
- **Unit tier (121 new vm/ tests).** Each Task ships its own
  TDD-first test file plus a full M3 integration test
  (`test_m3_integration.py`) that exercises a 2-service registry,
  asserts dispose / build counts during switches, and verifies hub
  propagation end-to-end.

### Changed

- `services/__init__.py` re-exports `Service` / `ServiceRegistry` /
  `ServiceDescriptor` / `ServiceNotFound` from
  `aws_tui.vm.services_protocol` so the `services/` subtree can write
  `from aws_tui.services import ServiceRegistry` without breaking the
  vm/ → services/ layer-rule.
- M3 plan revised in-flight to document the actual VMx API
  (builder-pattern instantiation, no static `.builder()` on
  `AggregateVM3`, `.children(factory)` on composites, etc.).

## [0.3.0] - 2026-06-14

### Added

- **Domain layer (M2).** Norton-Commander unifier landed under
  `src/aws_tui/domain/`:
  - `filesystem.py` — `FileSystemProvider` Protocol + `PathRef`
    (immutable posix-segment path), `FileEntry` / `EntryKind`,
    `TransferProgress`, and the `ProviderError` taxonomy
    (`NotFoundError`, `PermissionDeniedError`, `ConflictError`,
    `ProviderUnreachableError`) per spec §7.2.
  - `local_fs.py` — `LocalFS` on `anyio.Path` + `aiofiles`. Symlinks
    surface as `EntryKind.SYMLINK`; `shutil.rmtree` runs on the
    threadpool; OSError → ProviderError mapping covers
    ENOENT/EACCES/EPERM/EEXIST/ENOTEMPTY/EISDIR/ENOTDIR.
  - `s3_fs.py` — `S3FS` on `aioboto3`. `bucket=None` lists buckets at
    root; `list_objects_v2` with `Delimiter="/"` + continuation-token
    pagination; `mkdir` writes a `/`-suffixed marker object;
    `delete` enumerates and `DeleteObjects`-batches up to 1000 keys
    per call; `rename` is server-side copy + delete; `write_stream`
    adapts the async source iterator into an awaited
    `upload_fileobj` so multipart works end-to-end. Botocore
    `ClientError` codes map to the ProviderError taxonomy;
    `EndpointConnectionError` → `ProviderUnreachableError`.
  - `cross_fs.py` — `CrossFsCopy` + `CrossFsMove` stream between any
    pair of providers, recurse into directories, and honour four
    `ConflictResolution` modes (`ERROR` / `OVERWRITE` / `SKIP` /
    `RENAME` — the last appends `" (1)"`, `" (2)"`, ... preserving
    the file extension). `move` only deletes the source after the
    destination write fully completes.
  - `transfer_journal.py` — append-only JSONL journal at
    `~/.cache/aws-tui/transfers/<id>.jsonl` with
    `begin / record_part / mark_finished / mark_aborted /
    find_unfinished / purge` — the persistence layer for M6's
    crash-resume modal.
- **Unit tier (79 new tests).** PathRef algebra, `InMemoryFS` provider
  contract, LocalFS (incl. 16 MiB round-trip + chmod-0 permission
  denial), S3FS against `moto.server.ThreadedMotoServer` (an HTTP
  mock so aiobotocore's awaited response body works), CrossFsCopy
  across all four provider pairs, and the journal replay.
- **Integration tier.** New `tests/integration/` runs against a real
  MinIO container via `testcontainers[minio]>=4`. Marked
  `@pytest.mark.integration`, opt-in via `uv run pytest -m
  integration`; skips cleanly if Docker is unavailable. Nine tests
  cover S3FS roundtrip (small + 16 MiB multipart), list/delete,
  bucket enumeration, and CrossFsCopy/Move across LocalFS↔MinIO and
  MinIO↔MinIO.
- **CI.** New `integration` job in `.github/workflows/ci.yml` runs on
  `ubuntu-22.04` (Docker available on GitHub-hosted runners) and
  executes the integration tier in parallel with the existing
  `unit` matrix.

### Changed

- Dev deps now include `moto[server,s3]>=5`, `testcontainers[minio]>=4`,
  and `types-aiofiles>=23`. Strict mypy stays clean.

## [0.2.0] - 2026-06-14

### Added

- **Infrastructure layer (M1).** Six independent boundary-layer modules
  under `src/aws_tui/infra/`, each unit-tested against tmp dirs:
  - `LogSink` — JSON-lines log writer with `RotatingFileHandler`
    rotation (5 MiB × 5 backups by default) at `~/.cache/aws-tui/log/`.
  - `ConfigStore` — TOML read/write of `~/.config/aws-tui/config.toml`
    via stdlib `tomllib` + `tomli-w`; atomic save via tempfile +
    `Path.replace`; `ConnectionEntry` / `Defaults` / `Keybindings` /
    `Config` frozen dataclasses; `kind` validation.
  - `KeychainBackend` protocol with `Keyring` (delegates to the
    `keyring` library) and `InMemoryKeychain` (test fake).
  - `ConnectionResolver` — unions explicit `[connections.*]` entries
    with AWS profiles auto-discovered from `~/.aws/{config,credentials}`
    via stdlib `configparser`; dispatches s3-compatible `credentials`
    against `keychain:` / `env:` / `aws-profile:` / `static` sources;
    `materialize()` promotes auto entries into the config file.
  - `AwsSession` — offline SSO cache probe (locates the cache file via
    `sha1(sso_session)` or `sha1(sso_start_url)`, reads `expiresAt`,
    compares against now-UTC with a 60-second skew buffer) and
    `aioboto3` client factory with botocore retries (adaptive, 6
    attempts), 10/60 s timeouts, force-path-style addressing, and
    `aclose_all_clients()` for graceful shutdown.
  - `ThemeStore` — layered `.tcss` loading (built-in via
    `importlib.resources` < user theme < user overlay); ships
    placeholder files for the four built-in themes (carbon, voidline,
    lattice, amber) to be filled in M5.
  - `KeymapStore` — action - keystroke indirection baked with the
    spec §4.2 defaults; overlay replaces per-action keys wholesale and
    refuses to introduce unknown actions.
- Integration sanity test composes all six components against tmp dirs
  to guard against circular imports and verify end-to-end probe success.
- Per-module strict-mypy + ruff + layer-rule clean.

### Changed

- Mypy config now ignores missing imports for `aioboto3` and `botocore`
  (no upstream stubs).

## [0.0.1] - 2026-06-14

### Added

- Initial project scaffold (M0): public GitHub repo, MIT license, VMx submodule, uv-managed dependencies, src-layout, hello-world Textual `AwsTuiApp` with `q`-to-quit, CI matrix on macos-14 / ubuntu-22.04 across Python 3.11–3.13.
- Full design spec at `docs/superpowers/specs/2026-06-13-aws-tui-design.md`.

[Unreleased]: https://github.com/thekaveh/aws-tui/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/thekaveh/aws-tui/compare/v0.7.0...v0.9.0
[0.7.0]: https://github.com/thekaveh/aws-tui/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/thekaveh/aws-tui/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/thekaveh/aws-tui/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/thekaveh/aws-tui/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/thekaveh/aws-tui/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/thekaveh/aws-tui/compare/v0.0.1...v0.2.0
[0.0.1]: https://github.com/thekaveh/aws-tui/releases/tag/v0.0.1
