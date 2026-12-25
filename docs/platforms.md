# Supported Platforms

aws-tui runs on macOS, Linux, and Windows through one shared application and
service architecture. Platform adapters handle native config and cache paths,
atomic file replacement and synchronization, local filesystem identity and
containment, and the operating-system credential store. Terminal and font
capabilities also differ by platform.

## 1. Quick reference

| OS | Recommended terminal | Recommended font | Config dir | Cache dir |
|---|---|---|---|---|
| **macOS** | Terminal.app, iTerm2, Warp, kitty | SF Mono (default), Fira Code, JetBrains Mono | `~/Library/Application Support/aws-tui` (new installs), `$XDG_CONFIG_HOME/aws-tui` when that is set and platformdirs supports it ([macOS](#3-macos)), or `~/.config/aws-tui` (existing) | `~/Library/Caches/aws-tui`, `$XDG_CACHE_HOME/aws-tui` when that is set and platformdirs supports it, or `~/.cache/aws-tui` (existing) |
| **Linux** | GNOME Terminal, Konsole, Alacritty, kitty, WezTerm | Any Nerd Font / Powerline-aware font | `$XDG_CONFIG_HOME/aws-tui` (defaults to `~/.config/aws-tui`) | `$XDG_CACHE_HOME/aws-tui` (defaults to `~/.cache/aws-tui`) |
| **Windows** | **Windows Terminal 1.18+** hosting **PowerShell** (5.1 or 7+) | Cascadia Code (Windows Terminal default) | `%APPDATA%\aws-tui` | `%LOCALAPPDATA%\aws-tui\Cache` |

The legacy `~/.config/aws-tui` location is preferred when it already exists on disk (macOS / Linux upgrade path). Thus, an existing install is never silently abandoned for the new platform-native slot.

### 1.1. Keyboard shortcuts and terminal input

Letters and named keys work in every terminal. Some shortcuts combine
modifiers. They include `Ctrl+Enter`, `Ctrl+Space`, `Ctrl` with a digit,
`Alt+Enter`, `Ctrl+Alt` with a letter, and `Ctrl+Alt+Shift+S`. aws-tui receives these only when the terminal reports
them through the kitty keyboard protocol, which aws-tui requests at startup.
Other terminals send some of them as another key. For example, `Ctrl+Enter`
arrives as `Enter`, `Ctrl+2` arrives as `Ctrl+@`, and `Ctrl+Alt+F` arrives as
`Ctrl+F`.

On macOS, `Alt` shortcuts such as `Alt+E` and `Alt+U` also need the Option
key to send Meta (in some terminals, "Esc+"). Otherwise Option types a
character, for example `ç` for Option+C.

Every keymap action stays available from the command palette (`:` or `Ctrl+K`). In
Athena, the **SQL** menu and the Run button (`▶`) also give the SQL actions.
Inside the Glue comparison, `Ctrl+1` / `Ctrl+2` have no palette command; `Tab`
reaches both source selectors.

## 2. Windows — the supported launch path

The two things to get right on Windows are the **terminal host** and the
**font** — not the shell. PowerShell 5.1 (ships with Windows 10/11),
PowerShell 7+, and even `cmd.exe` all work; aws-tui doesn't shell out to
the launching command processor for anything user-visible.

### 2.1. Tested terminal host

aws-tui's banner, box-drawing borders, and 24-bit theme gradients all
need a terminal that supports:

- 24-bit truecolor escape sequences
- Unicode box-drawing characters (`╔ ═ ╗ ║ ╝`, `█ ▓ ▌`, etc.)
- The Kitty / VT mouse protocol so multi-select via Ctrl+Click works

**Windows Terminal 1.18 or newer** is the tested and recommended host. It
ships by default on Windows 11 and is a one-click install from the Microsoft
Store on Windows 10. Other modern truecolor terminals, including WezTerm, may
work but are not part of the supported test matrix. The
legacy `conhost.exe` (the console window you get if you launch
`powershell.exe` directly without Windows Terminal) does **not** support
24-bit color reliably and is **not supported**.

### 2.2. Launching

1. Open Windows Terminal.
2. Open a PowerShell tab (the default profile on Windows 11).
3. Install Git, a supported Python version and your chosen installer.
4. Follow [Installation](install.md) for checkout setup or a standalone installation.
5. From a checkout, run this command at the repository root:
   ```powershell
   uv run aws-tui
   ```
   For a standalone installation, run `aws-tui` instead. The standalone installer
   can be `uv tool install` or `pipx`; `pipx` is optional.

### 2.3. Font

Windows Terminal's default font is **Cascadia Code**, which already
ships with every box-drawing glyph aws-tui needs. Another font can show
boxes instead of `█` in the banner.

Open *Settings → Profile → Appearance → Font face*. Select Cascadia Code or a Nerd Font.
Fira Code Nerd Font and JetBrains Mono Nerd Font are examples.

### 2.4. AWS profile resolution on Windows

The AWS CLI uses identical default paths on every OS: `~/.aws/config` and
`~/.aws/credentials`, where `~` is `%USERPROFILE%` on Windows
(`C:\Users\<you>\.aws\config`). `AWS_CONFIG_FILE` and
`AWS_SHARED_CREDENTIALS_FILE` override those paths; aws-tui expands `%VAR%`,
`$VAR`, and `~` in their values. Silent SSO discovery and the
`AWS_DEFAULT_PROFILE` / `AWS_PROFILE` startup precedence work the same way as
on macOS/Linux. See [Environment variables](configuration.md#2-environment-variables) in the
Configuration Reference.

## 3. macOS

Any modern terminal displays aws-tui: Terminal.app, iTerm2, Warp, kitty,
Alacritty. The default SF Mono font has the full box-drawing range; Fira Code
or JetBrains Mono are popular alternatives.

Some shortcuts need more than display support. `Alt` shortcuts need the
Option key to send Meta, and shortcuts such as `Ctrl+Enter` need the kitty
keyboard protocol. See
[Keyboard shortcuts and terminal input](#11-keyboard-shortcuts-and-terminal-input).

If you set `$XDG_CONFIG_HOME` or `$XDG_CACHE_HOME`, aws-tui follows them on
macOS too, in place of the `~/Library` folders. This works when the installed
platformdirs supports it: the locked 4.16.0 does, but 4.4.0 and earlier always
use `~/Library`. An existing legacy
`~/.config/aws-tui` or `~/.cache/aws-tui` directory still wins, as on
[Linux](#4-linux).

### 3.1. Window resize

A terminal has two ways to tell a full-screen app that its window changed
size. One is the kernel's `SIGWINCH` signal; the other is the newer in-band
window-resize protocol (DEC private mode 2048). Textual 8.2.8 stops listening to
`SIGWINCH` altogether the moment a terminal accepts mode 2048, leaving the
in-band report as the only channel.

If one report is missed, the app keeps painting the old geometry. The reported case was a macOS Space switch that resized a window on an inactive desktop. Text runs past
the edge or the layout sits in a corner; keys still work, but nothing you
can do inside the app repairs it.

aws-tui therefore starts with the in-band protocol off and `SIGWINCH` back
in charge. The switch is Textual's own `TEXTUAL_SMOOTH_SCROLL` variable,
which despite its name gates exactly one thing in Textual 8.2.8: whether
mode 2048 is negotiated at all.

| You set | Result |
|---|---|
| nothing | In-band resize off, `SIGWINCH` resize on. This is the default. |
| `TEXTUAL_SMOOTH_SCROLL=1` | Textual's own default back: in-band resize on, `SIGWINCH` ignored. |
| `TEXTUAL_SMOOTH_SCROLL=0` | Identical to the default; set it explicitly if you want it pinned. |

**What the default gives up.** Two pointer niceties ride on that same
negotiation, and turning it off loses both:

- A **scrollbar drag animates towards the pointer instead of tracking it.**
  Textual only sets `App.supports_smooth_scrolling` when the in-band report
  arrives, and the scrollbar asks for an animated scroll whenever it is
  false.
- **Mouse coordinates stay whole cells rather than sub-cell pixels.**
  Textual requests pixel-precision mouse reporting (DEC mode 1016) only from
  the same branch, so it is never requested here.

Neither touches layout, colours, or what the panes contain. Neither is new on Terminal.app or iTerm2: they never negotiate mode 2048, and Textual skips iTerm2 deliberately. Both have always behaved this way there. The same applies to Windows, whose driver has no in-band resize path.

The default only changes behavior on a terminal that advertises the mode, such as Ghostty, WezTerm, or kitty. There it trades a smoother drag for a window size the app can always recover. Set `TEXTUAL_SMOOTH_SCROLL=1` if you
would rather have it the other way round.

## 4. Linux

Any modern terminal emulator with truecolor support: GNOME Terminal,
Konsole, Alacritty, kitty, WezTerm. Install a Powerline-aware or Nerd
Font for full box-drawing glyph support.

If you set `$XDG_CONFIG_HOME` or `$XDG_CACHE_HOME`, aws-tui follows
them through `platformdirs` on fresh installs. One upgrade caveat: an existing legacy `~/.config/aws-tui` or `~/.cache/aws-tui` directory wins. This prevents existing users from silently launching against an empty config/cache root.

## 5. What's not supported

- **Legacy Windows `conhost.exe`** — no 24-bit color, missing glyphs.
- **PowerShell ISE** — ANSI sequences are printed literally instead of
  being interpreted.
- **`tmux` / `screen` over SSH without truecolor passthrough** — set
  `set-option -ga terminal-overrides ",xterm-256color:Tc"` in your
  `~/.tmux.conf` so the gradient survives the multiplexer.

## 6. Reporting a rendering bug

If the banner gradient or box-drawing chars look wrong on your stack, file
an issue in the issue tracker of the thekaveh/aws-tui GitHub repository.
Include:

- OS + version
- Terminal emulator + version
- Font + size
- Output of `echo $TERM` (Linux/macOS) or `$env:TERM` (PowerShell)
- A screenshot of the launch screen
