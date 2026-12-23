# Theming

aws-tui includes ten built-in themes: four dark, three light and three community
palettes. Choose a default theme or customize its appearance with `.tcss` files.

## 1. Built-in themes
| Theme | Vibe | Borders | Accent |
|---|---|---|---|
| `carbon` (default) | Near-monochrome, macOS-quietness | solid | ice-blue (`#6fb8ff`) |
| `voidline` | Neon cyan + magenta on near-black; Tron / Blade Runner | heavy double-line `╔══╗` | cyan + magenta |
| `lattice` | Mint-teal + lavender on deep teal | rounded `╭─╮` | mint (`#4ce0d2`) |
| `amber` | Retro phosphor monitor | thick block | amber (`#ffb000`) |
| `solarized-light` | Ethan Schoonover's cream + muted accents (Solarized Light) | rounded `╭─╮` | Solarized blue (`#268bd2`) |
| `github-light` | Primer-style clean white with link-blue accent | rounded `╭─╮` | link blue (`#0969da`) |
| `one-light` | Atom One Light pastels on near-white | rounded `╭─╮` | One blue (`#4078f2`) |
| `nord` | Sven Greb's Arctic Polar Night with Frost accents | rounded `╭─╮` | Frost cyan (`#88c0d0`) |
| `dracula` | Zeno Rocha's purple-and-pink on deep blue | rounded `╭─╮` | purple (`#bd93f9`) |
| `gruvbox-dark` | Pavel Pertsev's warm earth tones (mahogany → mustard) | rounded `╭─╮` | gold (`#fabd2f`) |

Carbon uses one primary accent color and three text levels: primary, secondary
and label. Semantic colors distinguish success and status, warnings, and
destructive or error states.

## 2. Selecting a theme
In config:

```toml
# <config-dir>/config.toml
[defaults]
theme = "voidline"
```

At runtime via the keyboard:

```
t                       # open the theme picker modal
↑ ↓                     # arrow to the theme you want
Enter                   # apply
```

Or skip the modal entirely and cycle to the next theme:

```
Shift+T                 # cycle: carbon → voidline → lattice → amber →
                        # solarized-light → github-light → one-light →
                        # nord → dracula → gruvbox-dark → carbon ...
```

The switch lives only for the session unless you also update
`config.toml`. No restart needed — `ThemeChangedMessage` reflows
the active stylesheet on the fly.

The command palette has two working global theme commands. `:` then **Theme picker** opens the same picker as `t`. `:` then **Cycle theme** has the same effect as `Shift+T`. Per-theme dynamic entries such as
`theme switch ▸ voidline` remain deferred and are not registered, so use
**Theme picker** to select a specific built-in or custom theme.

## 3. User overrides
### 3.1. Single-token overrides
Drop `<config-dir>/theme.tcss` to override individual tokens of
the active built-in. The overlay layers on top of the built-in CSS so
you can adjust one or two colors without forking the whole theme:

```tcss
/* <config-dir>/theme.tcss */

Screen {
    background: #050810;     /* override `bg` */
}

.modal-title {
    color: #ff3df8;          /* recolor modal titles */
}
```

### 3.2. Full custom themes
Drop a full `.tcss` file under `<config-dir>/themes/<name>.tcss` and select
it with `t` or `:` then **Theme picker**. A full replacement bypasses the built-in composition. Use a repository checkout to compose the raw built-in theme, then the shared operational layer, in that file:

```bash
# Ask aws-tui for its own config folder. On macOS, do not create
# ~/.config/aws-tui by hand: aws-tui then reads that empty folder instead.
THEME_DIR="$(uv run python -c 'from aws_tui.infra.paths import config_home; print(config_home() / "themes")')"
mkdir -p "$THEME_DIR"
cat src/aws_tui/ui/themes/carbon.tcss \
    src/aws_tui/ui/themes/operational-panes.tcss \
    > "$THEME_DIR/midnight.tcss"
```

`operational-panes.tcss` retains the Glue and Athena borders and focus
styling that built-in themes receive automatically.

Each built-in theme follows its `Screen` rule with
`ModalScreen { background: $bg 60%; }` (70% in voidline). The `Screen` rule
also matches dialog screens, so a theme without the `ModalScreen` rule shows
every dialog on an opaque background that hides the app behind it. Per-theme dynamic entries
such as `theme switch ▸ voidline` remain deferred and are not a way to select
a custom theme.

### 3.3. Hover styles
Do not put `:hover` on `Pane`, `DualPane`, `#pane-body`, `Screen` or any other
container of the file rows. On each pointer move, Textual restyles the hovered
widget and every row in it, so a large folder stops responding while the pointer
moves. `:hover` on `.entry-row` itself is fine.

Textual treats a widget as hover-styled when it has a type, class or ID from the
last part of any selector in a rule set that uses `:hover`. Keep those names off
row containers. For example, `ModalButton:hover, ModalButton.-focused` makes the
focused file pane hover-styled, because that pane also has the `-focused` class.

## 4. Palette tokens
The Carbon palette uses these tokens:

| Token | Hex | Use |
|---|---|---|
| `bg` | `#0d0e10` | Frame background |
| `bg-alt` | `#17191e` | Zebra stripe on odd listing rows |
| `bg-elev` | `#14161a` | Elevated chrome (breadcrumb, footer, modals) and scrollbar tracks |
| `bg-sel` | `#1c303b` | Selected row tint |
| `rule-dim` | `#2a2d33` | Thin dividers |
| `rule-accent` | `#6fb8ff` | Active-input border (command palette) |
| `text` | `#e6e8eb` | Primary values |
| `text-muted` | `#8a8e96` | Secondary values |
| `text-dim` | `#5e6470` | Labels and scrollbar thumbs |
| `accent` | `#6fb8ff` | Focused/actionable glyphs |
| `accent-soft` | `#cfe4ff` | Secondary accent surfaces |
| `accent-hot` | `#c9a0ff` | Command palette `:` glyph |
| `success` | `#5cd693` | SSO ok, transfer up arrow |
| `warning` | `#f0c674` | Auth-pending state |
| `danger` | `#ff6b7a` | Destructive op modal accents |

Every shipped theme defines the same token set. Read any of them directly at `src/aws_tui/ui/themes/<name>.tcss`. That file is the palette, so it cannot drift from what the app renders.

## 5. How the loader works
`infra/theme_store.py` reads the active theme by:

1. Loading the raw built-in `<name>.tcss` from package data via
   `importlib.resources`, then appending `operational-panes.tcss` as the
   shared operational layer.
2. If `<config-dir>/themes/<name>.tcss` exists, **replacing** that composed
   built-in. The full replacement bypasses the built-in composition (the raw
   built-in theme, then the shared operational layer).
3. If `<config-dir>/theme.tcss` exists, **appending** it last to the
   active CSS (overlay always wins).
4. Returning the combined string; `App.stylesheet.add_source` injects
   it as additional rules and `App.stylesheet.update(self)` reflows.

The overlay layering means you can keep the built-in look and adjust
just one or two colors without copying the entire theme.

## 6. Snapshot tests
The ten themes are pinned by snapshot goldens in
`tests/snapshot/__snapshots__/` across the checked-in snapshot suites.
Recount with:

```bash
find tests/snapshot/__snapshots__ -name '*.raw' | wc -l
find tests/snapshot/__snapshots__ -mindepth 1 -maxdepth 1 -type d | wc -l
```

Every new widget snapshot is paired with a content-presence guard test so a
visually plausible blank rendering cannot pass unnoticed. Updates:
`uv run pytest tests/snapshot --snapshot-update`. Snapshots are
checked on Python 3.12 on Ubuntu and macOS to detect platform-specific rendering
drift. Hosted checks are manual-only; run applicable snapshot checks locally.
