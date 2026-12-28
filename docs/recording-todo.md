# Recording TODO

> Items the maintainer (i.e. **you**) needs to record manually before
> the v0.9.0 development docs feel complete. These artifacts require a
> manual terminal recording session, so this file is a hand-off list. Each
> item lists where it lands in the docs and the rough recipe.

Before you start, install asciinema (for example `brew install asciinema`). Run the
recipes from a checkout after `uv sync --locked`, and use `uv run aws-tui` in place of
`aws-tui`.

Place finished recordings under `assets/recordings/` (create if missing) and
screenshots alongside the existing one in `assets/screenshots/`, then
embed them at the section named in each item:

- For `.cast` files: `[![asciicast](https://asciinema.org/a/<id>.svg)](https://asciinema.org/a/<id>)`
- For PNG in `README.md`: `\![<alt>](assets/screenshots/<file>.png)`
- For PNG in a `docs/` page: `\<img src="../assets/screenshots/<file>.png" alt="<alt>">`,
  as in `docs/index.md`. The docs build copies and rewrites only `<img>` embeds.

Remove the leading backslash when you embed either PNG form.

## 1. Quickstart launch (`README.md` hero)

Format: asciinema, 30 seconds, 100×30.

Recipe:

```bash
asciinema rec -t "aws-tui quickstart" --idle-time-limit 1 \
    assets/recordings/quickstart.cast
# inside the recording:
aws-tui
# wait for the dual-pane to render with default Carbon theme
# arrow down a few times in the S3 pane to show navigation
# press q to exit
```

Embed under the README hero image / status block if a fresh terminal
recording is still useful after the current hero asset.

## 2. First-run startup placeholder (`README.md` Quickstart section)

Format: PNG screenshot at 120×40.

Recipe:

```bash
# Force the current no-connection startup path with an isolated HOME.
# On Linux, unset XDG_CONFIG_HOME and XDG_CACHE_HOME first if they are set;
# aws-tui honors them there and not the temporary HOME.
tmp_home="$(mktemp -d)"
HOME="$tmp_home" aws-tui
# take a screenshot of the local-only/no-connection placeholder
# (macOS: Cmd+Shift+4, drag the terminal window). Save as
# assets/screenshots/first-run-voidline.png.
# Cleanup after the recording:
rm -rf "$tmp_home"
```

For a more striking image, set the `voidline` theme in the temporary HOME.
`theme` is a `[defaults]` key; aws-tui refuses a top-level `theme`. Run these
lines after the `mktemp` line and before `aws-tui`. They ask aws-tui for the
config folder of that HOME:

```bash
config_dir="$(uv run python -c 'import os, sys; os.environ["HOME"] = sys.argv[1]; from aws_tui.infra.paths import config_home; print(config_home())' "$tmp_home")"
mkdir -p "$config_dir"
printf '[defaults]\ntheme = "voidline"\n' > "$config_dir/config.toml"
```

The current capture should show only shipped behavior; there is no separate
welcome-modal recording.

## 3. S3 to local copy walkthrough (cookbook: connect to S3Mock)

Format: asciinema, 60 seconds, 120×40.

Recipe:

```bash
asciinema rec -t "aws-tui: S3Mock to local copy" \
    assets/recordings/s3mock-copy.cast
# inside:
aws-tui
# Shift+S until the left pane's bottom border reads s3-compatible · s3mock-local · localhost:9000
# navigate into a bucket
# use Shift+Down or Ctrl+Click to mark two files
# c (copy)
# confirm
# transfers overlay shows progress
# q
```

Embed below the "Use it" step of the S3Mock recipe in
[cookbook.md](cookbook.md#15-use-it).

## 4. Theme switch (cookbook: switch theme)

Format: asciinema, 20 seconds, 120×40.

Recipe:

```bash
asciinema rec -t "aws-tui: theme switch" \
    assets/recordings/theme-switch.cast
# inside:
aws-tui
# t
# select voidline -> Enter
# pause 2 seconds to admire
# Shift+T until amber is active
# pause 2 seconds
# q
```

Embed below the "One-off (session-only)" step of the theme recipe.

## 5. Transfer-journal diagnostics

Format: asciinema, 60 seconds, 120×40.

Recipe:

```bash
# Step 1: seed a fake unfinished journal:
CACHE_DIR="$(uv run python -c 'from aws_tui.infra.paths import cache_home; print(cache_home())')"
mkdir -p "$CACHE_DIR/transfers"
cat > "$CACHE_DIR/transfers/5eedabc05eedabc0.jsonl" <<'EOF'
{"kind":"begin","transfer_id":"5eedabc05eedabc0","source_uri":"local:///tmp/api.json","destination_uri":"s3://bucket/api.json","bytes_total":4200000,"upload_id":"mpu-zzz","ts":"2026-06-13T23:45:11Z"}
{"kind":"part","part_index":1,"etag":"\"a\"","bytes_written":2097152,"ts":"2026-06-13T23:45:13Z"}
EOF

asciinema rec -t "aws-tui: transfer journal diagnostics" \
    assets/recordings/transfer-journal.cast
# inside:
ls -l "$CACHE_DIR/transfers"
aws-tui
# verify startup does not claim to resume or abort the stale journal
# q
```

Cleanup after recording: `rm "$CACHE_DIR/transfers/5eedabc05eedabc0.jsonl"`.

The current **History / Recovery** window opens with `Ctrl+T` and can start an
explicit new copy from validated metadata. This legacy journal demonstrates
diagnostics only; do not present it as resumable multipart work.

## 6. Crash dump (interactive modal deferred)

Format: terminal text or PNG screenshot of the generated dump path.

Recipe:

The crash dump writer is live. The interactive crash modal exists as UI
scaffolding but is not wired into the unhandled exception path. Do not record
or claim the modal until that hosting integration ships.

To capture the current behavior:

1. Trigger an unhandled exception only in a disposable local checkout.
2. Record the redacted dump path under `<cache-dir>/crash/`.
3. Revert the temporary exception before committing.

Embed the resulting artifact below the "What gets dumped on a crash" section in
[cookbook.md](cookbook.md#45-what-gets-dumped-on-a-crash).

## 7. When you're done

Once the artifacts land, embed them in the target sections named above
and (optionally) delete this file. The CHANGELOG entry for the
docs-completion can be a trailing `docs:` commit.
