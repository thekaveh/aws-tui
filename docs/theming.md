# Theming

aws-tui includes ten built-in themes: four original dark themes, three light themes
and three more dark themes.
palettes. Choose a default theme or customize its appearance with `.tcss` files.

## 1. Built-in themes
| Theme | Vibe | Borders | Accent |
|---|---|---|---|
| `carbon` (default) | Near-monochrome, macOS-quietness | solid | ice-blue (`#6fb8ff`) |
| `voidline` | Neon cyan + magenta on near-black; Tron / Blade Runner | heavy double-line `╔══╗` | cyan + magenta |
| `lattice` | Mint-teal + lavender on deep teal | rounded `╭─╮` | mint (`#4ce0d2`) |
| `amber` | Retro phosphor monitor | thick block | amber (`#ff9d3a`) |
| `solarized-light` | Ethan Schoonover's cream + muted accents (Solarized Light) | rounded `╭─╮` | dark blue (`#006f9e`) |
| `github-light` | Primer-style clean white with link-blue accent | rounded `╭─╮` | link blue (`#0969da`) |
| `one-light` | Atom One Light pastels on near-white | rounded `╭─╮` | blue (`#245dcc`) |
| `nord` | Sven Greb's Arctic Polar Night with Frost accents | rounded `╭─╮` | Frost cyan (`#88c0d0`) |
| `dracula` | Zeno Rocha's purple-and-pink on deep blue | rounded `╭─╮` | purple (`#bd93f9`) |
| `gruvbox-dark` | Pavel Pertsev's warm earth tones (mahogany → mustard) | rounded `╭─╮` | gold (`#fabd2f`) |

Carbon uses one primary accent color and three text levels: primary, secondary
and label. Semantic colors distinguish success and status, warnings, and
destructive or error states.

## 2. Selecting a theme
In config:

`<config-dir>` is aws-tui's configuration folder ([Configuration](configuration.md#1-file-locations)).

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
<a id="31-single-token-overrides" name="31-single-token-overrides"></a>

### 3.1. Overlay rules
Drop `<config-dir>/theme.tcss` to change a few rules of the active theme
without forking it. aws-tui appends this file after the active theme, built-in
or custom.

aws-tui adds the theme and the overlay as one stylesheet source, with the
overlay last. A token that you redefine in the overlay does not change the
theme's rules: they keep the old value. To change a theme rule, write that rule
in the overlay.

The effect of a redefined token depends on its name:

- A theme-only token, such as `$bg`, changes only the overlay rules that come
  after it.
- A Textual palette name, such as `$accent`, `$border`, `$surface` or
  `$foreground`, also changes the packaged CSS of the widgets and dialogs that
  mount later. If its value is not valid, aws-tui does not apply the overlay:
  at startup it uses the default `carbon` theme without your theme files, and
  a theme switch keeps the current theme.

An overlay rule replaces a theme rule only when its selector is at least as
specific. Copy the selector from the theme file at
`src/aws_tui/ui/themes/<name>.tcss`:

```tcss
/* <config-dir>/theme.tcss */

/* Title of confirmation dialogs */
ConfirmModal > Container > .modal-title {
    color: #ff3df8;
}

/* Shortcut keys in the bottom Commands pane */
HintLegend .hint-key {
    color: #ff3df8;
}
```

A shorter selector, such as `.modal-title`, loses to the theme's
`ConfirmModal > Container > .modal-title` rule.

The `Screen` rule also matches every dialog. If you change the `Screen`
background, add a `ModalScreen` rule after it. Otherwise every dialog hides the
app behind it:

```tcss
Screen { background: #050810; }
ModalScreen { background: #050810 60%; }
```

### 3.2. Full custom themes
Drop a full `.tcss` file under `<config-dir>/themes/<name>.tcss` and select
it with `t` or `:` then **Theme picker**. A full replacement bypasses the built-in composition. Use a repository checkout to compose the raw built-in theme, then the shared
operational layer, in that file. A standalone install carries the same files in the
`aws_tui.ui.themes` package; read them with `importlib.resources` instead of `src/`:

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

The picker also lists a custom theme that has an error. When the cursor moves
onto it, the current theme stays, and the help line at the bottom of the picker
shows `Could not apply <name>`. A toast and the log record the error. Move the
cursor to a theme that works to show the help line again.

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
| `bg-elev` | `#14161a` | Elevated chrome (footer, modals) and scrollbar tracks |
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

Of these tokens, `text`, `text-muted`, `accent`, `success` and `warning` are also Textual palette names. Redefining one of them in `theme.tcss` also changes the packaged CSS of the widgets and dialogs that open later ([§3.1](#31-overlay-rules)). The other tokens are theme-only. Textual names its own danger colour `$error`, so `danger` is theme-only. `$border`, `$surface` and `$foreground` are Textual palette names that are not in this table.

<a id="5-how-the-loader-works" name="5-how-the-loader-works"></a>

## 5. Related reading

<a id="6-snapshot-tests" name="6-snapshot-tests"></a>

Contributors can read how aws-tui composes the theme files in
[Architecture](architecture.md#12-theme-loading). Snapshot goldens pin the
rendering of every theme; see the [testing pyramid](architecture.md#5-testing-pyramid).
