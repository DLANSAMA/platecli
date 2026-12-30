# platecli user guide

The complete reference for `plate` — setup, configuration, slicing, monitoring, and every flag. If you're new here, start with the [README](https://github.com/DLANSAMA/platecli/blob/main/README.md) for installation and a quick tour.

**Contents**

- [Your first print](#your-first-print)
- [Setup](#setup)
- [OrcaSlicer](#orcaslicer)
- [Usage](#usage)
- [Guided mode (plate go)](#guided-mode-plate-go)
- [Full-screen mode (plate tui)](#full-screen-mode-plate-tui)
- [Monitoring a print](#monitoring-a-print)
- [Camera snapshots](#camera-snapshots)
- [Global flags](#global-flags)
- [Slicing & AMS](#slicing--ams)
- [Orientation: how the model sits on the plate](#orientation-how-the-model-sits-on-the-plate)
- [Config reference](#config-reference)
- [Use with AI agents](#use-with-ai-agents)
- [Features in depth](#features-in-depth)
- [Installing from source](#installing-from-source)
- [Troubleshooting](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md)
- [Support matrix](#support-matrix)
- [Project layout](#project-layout)
- [Documentation map](#documentation-map)

## Your first print

Four steps, in order. None of them needs a slicer setting or a flag.

1. **Install OrcaSlicer.** `plate` slices with it, and cannot slice without it.
   It is a *second* slicer app, separate from Bambu Studio — see
   [OrcaSlicer](#orcaslicer) for the one-line install on each platform.
2. **Turn on LAN mode** on the printer's touchscreen and note the three values
   shown next to it: the **IP address**, the **serial number**, and the
   **LAN access code**. The access code is *not* your Bambu account password,
   and it changes whenever LAN mode is toggled or the printer is factory-reset.
   If the printer's firmware has Bambu's authorization control, also turn on
   Developer Mode (see [Developer Mode](#developer-mode)).
3. **Run `plate setup`.** It asks for those three values and auto-detects
   OrcaSlicer. `plate doctor` afterwards checks the connection end to end
   (see [Setup](#setup)).
4. **Run `plate go`** and paste a model link or a local file. It asks for a
   material and a quality, shows the time and filament estimate, and starts
   the print only after you say yes. Plain `plate` in a terminal opens the same
   wizard (see [Guided mode](#guided-mode-plate-go)).

No printer within reach yet? `plate --sim status` fakes one so you can look
around, and `plate preflight` checks the local pieces (Python, OrcaSlicer,
profiles) without touching a printer.

Writing a script or driving `plate` from an agent instead? Use `plate job`
— see [Use with AI agents](#use-with-ai-agents) for the flags and for what
`--confirm` does and does not gate.

## Setup

Before running `setup`, turn on LAN mode on the printer and gather the three
values its touchscreen shows under network/LAN settings: the LAN IP address,
the serial number, and the LAN access code. The access code is **not** your
Bambu account password, and it is regenerated whenever LAN mode is toggled or
the printer is factory-reset — if `plate` suddenly cannot connect, read it off
the screen again and re-run `setup`.

Use the interactive `setup` command to create your config securely (it also
auto-detects [OrcaSlicer](#orcaslicer), which must be installed first if you
want to slice):

```bash
plate setup
```

Inspect, validate, or manage printer profiles at any time:

```bash
plate config show                # print config path + redacted contents (add --printer <name> for one profile)
plate config validate            # check config values without contacting the printer
plate config list                # list configured printer profiles
plate config use <name>          # set default_printer in config.json
plate config remove <name> --confirm  # remove a named printer profile
plate doctor                     # connectivity + cert-pin check (add -v for the LAN IP and full fingerprint)
```

Setup keeps your old config safe. Before it replaces a config that changed or
cannot be read, it saves a dated copy (`config.json.bak-<date>`, mode 0600) and
says where. A readable copy leaves out inline access codes; a copy of an unreadable
file is exact, so it may hold the code. If you point setup at a different printer
(a new serial), the settings tied to the old one (camera stream URL, ports,
container, certificate pin) are reset and setup lists them. The same printer at a
new IP keeps them. Non-interactive setup reads the printer's certificate once
(3 seconds at most), pins it, and prints it (short form, then in full; also
`cert_fingerprint` in `--json`). If the printer cannot be reached, setup still
finishes and warns that no pin was stored. An access code given on the command line
goes into a mode-0600 file next to `config.json`, not into `config.json`.

### Multiple printers

To manage more than one printer, pass `--printer <name>` to `plate setup`. Adding a named profile automatically migrates an existing single-printer `config.json` into the multi-printer `printers` mapping (preserving your existing printer as `default`) without touching your access-code files:

```bash
plate setup --printer office     # add or update the "office" profile
plate setup --printer garage     # add a second profile
plate config list                # show all profiles and the active default_printer
plate config use garage          # set default_printer to "garage"
plate status --printer office    # target "office" for a single command
PLATE_PRINTER=office plate status  # or target via environment variable
plate config show --printer garage # show redacted effective config for "garage"
plate config remove office --confirm  # remove a profile (requires --confirm)
```

`config remove` also deletes the profile's `access_code` / `access_code_<name>` file when it sits next to `config.json` and no other profile uses it. A secret file you placed elsewhere is never deleted. Removing the last profile leaves your shared settings (such as the slicer path) and no `printers` entry.

Target resolution precedence: `--printer <name>` > `PLATE_PRINTER` > `default_printer` in `config.json` > the sole profile when only one exists. If you remove the active `default_printer` while two or more profiles remain, `default_printer` is cleared so subsequent commands require `--printer <name>`, `PLATE_PRINTER`, or `plate config use <name>`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/doctor-dark.gif">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/doctor-light.gif">
  <img alt="plate doctor: config, MQTT, and FTPS health checks with TLS-pin verification against a real printer" src="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/doctor-dark.gif">
</picture>

### Supported printers

`plate` slices and prints for the single-nozzle models. For the dual-nozzle
models it monitors and uploads only: `status`, `doctor`, `upload` and
`snapshot` work, but `slice`, `print`, and `job` / `send` with `--confirm`
(without `--upload-only`) are refused with exit `1` (`failed_step: "config"`)
before any download, slice or upload. Dual-nozzle jobs need a per-nozzle AMS
mapping that `plate` does not build yet; `plate upload <file>` and start the
print on the printer's screen. `job` / `send` of an already sliced file without
`--confirm` (or with `--upload-only`) still uploads. A `job` / `send` without
`--confirm` that has to slice is refused too (exit `1`, `failed_step: "slice"`),
before any download, and `--dry-run` predicts it; a `.3mf`, a ZIP holding a
`.3mf`, and a URL whose path names no model file are judged after the download
or extraction, since their contents are unknown until then.

| `model` in config | Printer | Slices and prints | Camera | Needs OrcaSlicer |
|---|---|---|---|---|
| `P1P`, `P1S` | P1P, P1S | yes (run on real hardware) | direct | no minimum |
| `X1C`, `X1`, `X1E` | X1 Carbon, X1, X1E | yes | RTSP, opt-in streamer | no minimum |
| `A1`, `A1M` | A1, A1 mini | yes | direct | no minimum |
| `P2S` | P2S | yes | RTSP, opt-in streamer | 2.5.0 or newer |
| `H2S` | H2S | yes | RTSP, opt-in streamer | 2.5.0 or newer |
| `A2L` | A2L | yes | direct | 2.5.0 or newer |
| `H2D`, `H2DPRO`, `H2C`, `X2D` | H2D, H2D Pro, H2C, X2D | no: dual nozzle, monitor and upload only | RTSP, opt-in streamer | 2.5.0 or newer |

The P1P and P1S have run `plate`, and a contributor has printed with it on an A1
(firmware 01.05.00.00). For every other model, the profile
names, camera type and print-start format come from OrcaSlicer 2.5.2's
profiles and from the open-source ha-bambulab and Bambuddy clients, not from
hardware, so treat them as unverified. `plate setup --model` also accepts
`A1 mini`, `X1 Carbon` and `H2D Pro` as spellings. A model that is not in the
table is refused for slicing and printing rather than guessed. So is a missing
`model`: with none set, `slice`, `job`, `send`, `print`, `go` and `tui` stop with a
config error and tell you to run `plate setup --model <MODEL>`. `status`,
`files`, `upload`, `pause` and the like keep working. `--sim` uses a P1P.

The 2025 printers (P2S, H2S, A2L, H2D, H2D Pro, H2C, X2D) have no profiles in
OrcaSlicer older than 2.5.0. With an older OrcaSlicer, `plate preflight` and
`plate slice` report the missing machine profile and add "needs OrcaSlicer
2.5.0 or newer".

### Developer Mode

Printers whose firmware has Bambu's authorization control require every LAN
command to be signed. `plate` does not sign commands, so on such a printer
`plate status` still works but print starts and controls are refused or
dropped until Developer Mode is on. On the printer's screen, turn on **LAN Only
Mode** in the network (WLAN) settings, then **Developer Mode** below it.

This has a cost: with LAN Only Mode on, the printer leaves Bambu's cloud. The
Bambu Handy app and cloud printing stop working until you turn it off again.
Developer Mode also turns command signing off, so anyone on your network who
has the access code can control the printer (see [SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md)).

`plate status` and `plate doctor` show what the printer reports: `plate status`
warns when Developer Mode is off, and `status --json` and `doctor --json` carry
`developer_mode` (`true`, `false`, or `null`). `null` means the printer does not
say: its report carries no usable `fun` or `flag3` field. If a print is refused with
"verify failed", or print starts time out while `status` works, see
[Developer Mode](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md#a-print-is-refused-with-verify-failed-or-print-starts-time-out-developer-mode)
in the troubleshooting guide.

## OrcaSlicer

Slicing shells out to OrcaSlicer, so `plate` needs two paths: the **binary** and
the bundled **`resources/profiles/BBL`** directory. `plate setup` auto-detects
the usual locations; this section covers installing it and overriding the paths
when detection misses.

Check what was detected at any time:

```bash
plate preflight     # emits explicit `orca-slicer` and `profiles-dir` checks
```

The `profiles-dir` check passes only when the machine profile for your
configured `model` and `nozzle` is really there, the same file `plate slice`
loads; a folder that merely exists is not enough.

### Supported versions

Slicing is tested with OrcaSlicer **2.3.1** and **2.5.0 to 2.5.3** (Linux
AppImage builds; 2.4.x and the macOS and Windows builds of 2.5 have not been
run, and the Flatpak is [not supported yet](#install)).

OrcaSlicer 2.5 changed how the Bambu profiles ship. Up to 2.4 they are loose
JSON files under `resources/profiles/BBL/machine`, `process` and `filament`.
The 2.5 release builds pack them into one file, `resources/profiles/BBL.opc`,
and the `BBL` folder beside it keeps only a few lookup tables. (A 2.5 built from
source keeps the loose files, which `plate` reads as before; that was checked
with 2.5.2 and gives the same G-code as the packed file.) `profiles_dir` is the
same `resources/profiles/BBL` folder either way: when it has no `machine/`
folder and a `BBL.opc` sits next to it, `plate` reads the packed file and writes
it out once as loose JSON in your cache folder
(`~/.cache/platecli/orca-profiles` on Linux, `~/Library/Caches/platecli` on
macOS, `%LOCALAPPDATA%\platecli` on Windows; set `PLATE_CACHE_DIR` to move it).
It is written again only when OrcaSlicer's file changes, and deleting it is
safe.

If a later OrcaSlicer changes the packed format, `plate preflight` and
`plate slice` stop with "This OrcaSlicer version is not supported yet" and name
the newest version that is. They do not guess: a half-read profile would slice
with generic start G-code.

### Install

**Linux — distro package (simplest, if your distro has it)**

```bash
sudo pacman -S orca-slicer          # Arch
# Fedora/Debian: no official package; use the AppImage below
```

**Linux — AppImage (recommended)**

This is the Linux install slicing is tested with. Download the AppImage from the [OrcaSlicer releases page](https://github.com/OrcaSlicer/OrcaSlicer/releases),
then extract it so the `profiles/BBL` directory is reachable (an un-extracted
AppImage hides its resources):

```bash
mkdir -p ~/tools && cd ~/tools
mv ~/Downloads/OrcaSlicer_Linux_*.AppImage OrcaSlicer.AppImage
chmod +x OrcaSlicer.AppImage
./OrcaSlicer.AppImage --appimage-extract    # creates ~/tools/squashfs-root/
```

`~/tools/OrcaSlicer.AppImage` and `~/tools/squashfs-root/resources/profiles/BBL`
are both on the auto-detection list, so this layout needs no config.

Also install `xvfb` on a headless Linux machine — OrcaSlicer needs a display
even when slicing from the command line (`preflight` warns if `xvfb-run` is
missing).

**Linux — Flatpak (not supported yet)**

Slicing has never been run with the Flathub build
(`com.orcaslicer.OrcaSlicer`), and OrcaSlicer's own Flatpak manifest gives two
reasons to expect it to fail:

- It installs the profiles at `<location>/files/share/OrcaSlicer/profiles/BBL`
  (`flatpak info --show-location com.orcaslicer.OrcaSlicer` prints the
  location). Auto-detection tries `.../share/OrcaSlicer/resources/profiles/BBL`,
  which was a guess, so it does not find them.
- Its sandbox can read your home folder but not the system temp folder, where
  `plate` writes the settings files it hands to OrcaSlicer.

`plate setup` still finds the Flatpak's launcher, so on a machine with only the
Flatpak `plate preflight` reports the profiles as missing. Use the AppImage for
now.

**macOS**

Install OrcaSlicer from its `.dmg` into `/Applications` (or `~/Applications`),
both of which are auto-detected.

**Windows**

Run the installer from the OrcaSlicer releases page; the default
`Program Files` and per-user `Programs` locations are both auto-detected.

### Where plate looks by default

Best-match-first, exactly as auto-detection tries them:

| Platform | Binary | `profiles/BBL` |
|---|---|---|
| Linux | `orca-slicer` / `OrcaSlicer` / `orcaslicer` on `$PATH`, then `/usr/bin/orca-slicer`, `/usr/local/bin/orca-slicer`, `/opt/OrcaSlicer/orca-slicer`, the Flatpak exports (`{/var/lib,~/.local/share}/flatpak/exports/bin/<app-id>` for **both** app ids — current `com.orcaslicer.OrcaSlicer` first, legacy `io.github.softfever.OrcaSlicer` after), `~/Applications/OrcaSlicer.AppImage`, `~/tools/OrcaSlicer.AppImage` | `/usr/share/OrcaSlicer/resources/profiles/BBL`, `/opt/OrcaSlicer/resources/profiles/BBL`, the Flatpak app trees (`{/var/lib,~/.local/share}/flatpak/app/<app-id>/current/active/files/share/OrcaSlicer/resources/profiles/BBL`, both app ids — these were inferred and do not match where the current Flatpak puts them, see [Install](#install)), `~/tools/squashfs-root/resources/profiles/BBL` |
| macOS | `/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer`, `~/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer` | the matching `.../Contents/Resources/profiles/BBL` |
| Windows | Each of the three directories is probed for `orca-slicer.exe` first (current installer), then `OrcaSlicer.exe` (older builds): `%PROGRAMFILES%\OrcaSlicer\`, `%LOCALAPPDATA%\Programs\OrcaSlicer\`, `%PROGRAMFILES(X86)%\OrcaSlicer\` | the matching `...\OrcaSlicer\resources\profiles\BBL` |

A checkout-relative `../tools/OrcaSlicer.AppImage` (and its `squashfs-root`
profiles dir) is also probed, for running from a source tree.

### Overriding the paths

The supported way is `plate setup` — it accepts both as flags and writes them to
`config.json`, keeping every other value already there:

```bash
plate setup \
  --orca-slicer ~/apps/OrcaSlicer.AppImage \
  --profiles-dir ~/apps/squashfs-root/resources/profiles/BBL
```

Or edit `config.json` directly and set the `orca_slicer` and `profiles_dir`
keys (see [Config reference](#config-reference); there is no `plate config set`
— `plate config` supports `show`, `validate`, `list`, `use`, and `remove`).

When a configured path is wrong, `preflight` and `config validate` search for a
working install and tell you which path to use instead of failing with a generic
error. Verify with `plate preflight`.

If slicing still fails, see
[Troubleshooting](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md#orcaslicer-or-its-bbl-profiles-were-not-found).

## Usage

```bash
# Guided: paste a link, answer a few questions, print (asks before starting)
plate go
plate go "https://example.com/files/benchy.stl"

# Read-only: check connectivity and printer state (safe, no printer state changes)
plate status
plate doctor
```

For programmatic checks, `plate --json --version` emits JSON version details.

```bash
# Scripted full workflow: download, slice, upload, and START A PHYSICAL PRINT.
# --confirm is what starts the print; without it job/send still download,
# slice, and upload, then exit 0 with "status": "uploaded_not_printed".
plate job "https://example.com/files/benchy.stl" --confirm --json
```

## Guided mode (plate go)

`plate go` is an interactive wizard for printing from a URL without learning any slicer settings — OrcaSlicer still does the slicing underneath, so it must be installed. It is a front-end over the same pipeline as `plate job` — it collects your answers, builds the same request `job` would, and drives `download` → `slice` → `job` — so the result is identical; it just asks the questions instead of taking flags.

```bash
plate go                                                   # prompts for everything
plate go "https://example.com/files/benchy.stl"            # skips the first prompt
```

Bare `plate` (no subcommand) on an interactive terminal launches the same wizard. This is a convenience for people who just installed `plate` and typed it to see what happens; it only triggers when **both** stdin and stdout are TTYs and `--json` was not passed. In every non-interactive context — CI, pipes, `subprocess`, `plate | less`, or with `--json` — bare `plate` keeps its previous behavior: print help to stderr and exit `5`.

The wizard walks these steps:

1. **Source** — paste a direct STL/3MF/ZIP link or a local file path (re-prompts on a bad URL, up to three tries). If you paste a link to a model-sharing site, `go` says it does not download from there, offers to open the page in your browser (only if you say yes), then asks for the path of the file you downloaded.
2. **Printer** — shows the configured printer and asks you to confirm it. If no printer is configured yet, it offers to run `plate setup` for you first.
3. **Material** — `PLA` / `PETG` / `ABS` / `TPU`. Each preset carries the correct nozzle and bed temperatures. If your printer has an AMS, the currently-loaded filament is detected and offered as the default (marked *(detected in AMS)*); if that read fails for any reason, it falls back to `PLA` without slowing you down.
4. **Quality** — `draft` / `standard` / `fine` (mapping to OrcaSlicer's 0.28 / 0.20 / 0.12 mm profiles). The 2025 printers have no 0.28 mm preset, so `draft` picks the coarsest of the 0.28 and 0.24 mm presets the model has, which is 0.24 mm there. Their 0.12 mm preset is called "High Quality" (the H2D and H2D Pro call it "Fine"); `plate` finds a preset by its layer height.
5. **Supports** — one yes/no question for models with big overhangs.
6. **Preview** — it downloads and slices, then shows an estimated print time and filament weight *before* anything is sent.
7. **Confirm** — a default-**No** gate. Answering Yes is the deliberate-action equivalent of `job --confirm` and starts the print. Declining offers an upload-only path; declining that keeps the sliced file rather than deleting it.

The wizard never exposes raw slicer knobs (infill, walls, speeds, seams, `--set` overrides). For that level of control, or for scripts and AI agents, use `plate job <url> --confirm` directly — `plate go` deliberately requires an interactive terminal and `plate go --json` always errors with exit `5` (interactive mode has no machine contract).

## Full-screen mode (plate tui)

`plate tui` is a live view of your printer — state, temperatures, layer and progress, and the AMS trays, on one screen that keeps updating — with a job monitor that follows a running print to completion. Starting a print is built in too, through the same prepare-and-confirm flow the wizard uses, so you never have to leave the screen to do it. It is a *front-end*, not new machinery: it validates sources, reads the AMS, slices, and builds the `job` request through exactly the same shared code `plate go` uses, so the two cannot drift apart.

It needs the optional TUI extra (it is not a runtime dependency):

```bash
pip install 'platecli[tui]'   # or: uv tool install 'platecli[tui]'
plate tui
plate tui --sim               # explore every screen with a simulated printer
```

Without the extra, `plate tui` exits `1` (config error) with the install command. Like `plate go` it is interactive-only: `plate tui --json` and a non-TTY stdin both exit `5` with the standard error envelope (there is no machine contract — agents use `plate job`).

### Screens

| Screen | What it does |
|--------|--------------|
| **Dashboard** | The printer's state in words in the top bar (*Printing*, *Paused*, *Offline*…). The job panel shows the percent done in large type, time left and the clock time it should finish, the layer, and which tray is feeding. Nozzle and bed cards show the reading, what the heater is doing (*heating to 220 °C*, *heater off*) and the last few minutes of history. The AMS shows tray cards in each filament's reported colour, named A1–A4 / B1–B4 like Bambu Studio, with the active tray marked ▶ and how much is left. Refreshes on `Ctrl-R` and every 10 s while it is the active screen. An unreachable printer renders inline, and the app never crashes on it. |
| **Prepare** (`Ctrl-N`) | Source box (URL or local path, validated as you submit), material and quality presets with guidance, and a supports checkbox. The AMS-detected filament is pre-selected and tagged *(detected in AMS)* — unless you already picked something, in which case a slow AMS read never overrides you. "Prepare" downloads and slices in the background and shows the same preview the wizard prints (model, printer, material line, orientation, time/filament estimate). Above it, before *Start print…* can be pressed, it draws the pose that was sliced (from above and from the front) with one line about it: *Auto turned this model 90° about X · ctrl+b, then 0, keeps the file's orientation* when auto turned it, or a warning when the pose may not print. If the printer or OrcaSlicer is not configured, this screen is replaced by a message pointing at `plate setup` — the TUI never embeds setup. |
| **Orientation** (`Ctrl-B` or *Orient…* from prepare) | The model on the plate, drawn in the terminal (two pixels per character cell, in colour, so any terminal shows it), with surface that needs support tinted orange. Beside it: the pose's height, footprint, bed contact and overhang, whether it stands on its own, the CLI flags that select it (`--face 2 --rotate z=15`), and the ranked faces. It opens on the pose Prepare slices: the one chosen here before, or auto (face 1). `f`/`F` lays it on the next or previous face (face 1 is what `--orient auto` picks), `x`/`y`/`z` turn it 90° (with Shift, back), `[`/`]` spin it 15° on the plate, `a` picks face 1, `0` goes back to the pose it was exported in, `v` changes the view. Enter uses the pose; the next Prepare slices it that way and draws it. A link or zip is downloaded once to show it, and re-slicing in a new pose reuses that download. Not offered for a pre-sliced file. |
| **Settings** (`Ctrl-T` from prepare) | Advanced slice settings — the named `slice` flags grouped by Quality / Strength / Supports / Adhesion / Filament / Speed / Plate. Flags with a fixed set of options are dropdowns. Below the form, **Add an override** takes any other setting as a name, a bucket (*process* or *filament*, matching `--set` / `--set-filament`) and a value — run `plate slice --list-settings` to see what your profiles accept. Pending overrides are listed; click one to edit it, or remove it. A blank field keeps the profile default, exactly like leaving a flag off. Unsafe values are refused inline by the same checks the CLI runs. Disabled for pre-sliced sources, which are printed as-is. |
| **Confirm** | Start print / Upload only / Cancel. |
| **Monitor** (`Ctrl-W`) | Follows a running job with the dashboard's job panel and heater cards, polling faster, until the job reaches a terminal state (`FINISH` / `FAILED` / `STOP` / `IDLE`, the same set `plate status --monitor` uses). |
| **Help** (`F1` or `Ctrl-G`) | The key reference, always available. |

### Keys

| Key | Action |
|-----|--------|
| `F1` / `Ctrl-G` | Help overlay (also while typing in the source box) |
| `Ctrl-R` | Refresh the dashboard or the monitor; on the prepare screen, read the AMS trays again |
| `Ctrl-N` | New print (prepare flow) |
| `Ctrl-W` | Monitor the running job |
| `Ctrl-P` | Switch printer (from the dashboard) |
| `Ctrl-B` | See or change how the model lies on the plate (from the prepare screen) |
| `Ctrl-T` | Advanced slice settings (from the prepare screen) |
| `Ctrl-S` | Apply (on the settings screen) |
| `f` `F` `x` `y` `z` `[` `]` `a` `0` `v` | On the orientation screen, with the model focused: face, turn, spin, auto, as exported, view |
| `Esc` | Back: from prepare, from the confirm dialog, or from the monitor |
| `Ctrl-Q` | Quit (refused while an upload or print-start is in flight) |

To use the light theme, start with `TEXTUAL_THEME=platecli-light plate tui`.

Each screen's footer lists only the keys that do something there; the help overlay lists all of them.

### Safety model

The TUI keeps every guarantee the CLI makes:

- **A print starts only from the confirm dialog.** That dialog is the single place in the TUI that sets `confirm=True`; nothing else in the app can start a print.
- **Upload only** uploads the sliced file and leaves it unstarted — the same as `plate job` without `--confirm`.
- **Cancel keeps your work.** The sliced file is moved out of the temp directory and the app tells you where it is, exactly like the wizard's "Nothing sent. Sliced file kept at …".
- **Pause, resume and stop are confirmed and re-checked.** Their dialogs default to *Cancel*. On confirm the printer is read again, and the command is sent only if it still applies to the job the dialog was opened for; if the printer does not answer, nothing is sent.
- **Leaving the monitor is not stopping the print.** `Esc` stops watching; it never sends a stop or pause command.
- **Advanced settings cannot exceed CLI limits.** Every override goes through the same `slice` validation, so an unsafe temperature is refused in the form rather than sent to the printer. That includes OrcaSlicer's comma-list form (`400,220` is checked value by value) and any temperature that is not a plain number. G-code and post-processing settings (`filament_start_gcode`, anything with `gcode` in its name, `post_process`) and printer (machine) settings such as `printable_area` cannot be overridden at all: they would bypass these checks or slice for hardware your printer does not have. The **Applies to** dropdown is the routing, exactly as `--set` vs `--set-filament` is on the command line: a filament setting such as `filament_flow_ratio` sent as a process override is accepted by OrcaSlicer and then *silently ignored*, so the slice comes out unchanged. The picker starts every new key at *process* (the bucket a bare `--set` uses) rather than carrying your last choice over, so a process setting is never sent as a filament override by accident either.
- Quitting is refused while an upload or print-start is still running, so a physical action is never abandoned half-way.

### Where it runs

Textual is an optional extra, never a runtime dependency, so `plate go` keeps
working with nothing extra installed — on a dumb terminal, over a slow SSH link,
and with a screen reader, where a full-screen redraw is a liability. Both drive
the same pipeline, so nothing is out of reach either way. Scripts and AI agents
should use neither: `plate job <url> --confirm` is the machine path.

## Monitoring a print

`plate status --monitor` (alias `--wait`) follows a print until it reaches a
terminal state (`FINISH`, `FAILED`, `STOP`, or `IDLE`). For a human it renders a
live progress bar; for an agent, add `--json` to stream **newline-delimited
JSON** (NDJSON) — one compact object per change as the print advances:

```bash
plate status --monitor --json
```

```json
{"event":"update","command":"status","gcode_state":"RUNNING","mc_percent":42,"layer_num":50,"total_layer_num":200,"mc_remaining_time":33,"nozzle_temper":220,"nozzle_target_temper":220,"bed_temper":60,"bed_target_temper":60,"gcode_file":"model.gcode"}
{"event":"terminal","command":"status","gcode_state":"FINISH","mc_percent":100,"layer_num":200,"total_layer_num":200,"mc_remaining_time":0,"nozzle_temper":38,"nozzle_target_temper":0,"bed_temper":31,"bed_target_temper":0,"gcode_file":"model.gcode","job_seen":true}
```

The command's exit code is the print's outcome: `0` when it finished, `4` when it
ended as `FAILED` or `STOP` or went idle without finishing, `5` when you stop watching
with Ctrl-C, and `2` when the connection was lost for a minute. If
no print is running it waits 20 seconds for one to start, then ends with
`"job_seen": false` in the `terminal` event.

Each line is a self-contained JSON object, so an agent can consume the stream
incrementally and stop once it sees `"event":"terminal"`. Pair with `--sim` to
exercise the exact event shape without a printer. Schema: [`docs/schemas/status_event.json`](https://github.com/DLANSAMA/platecli/blob/main/docs/schemas/status_event.json).

## Camera snapshots

`plate snapshot` captures a JPEG image from the printer camera and saves it locally.

```bash
plate snapshot                          # saves printer_snapshot.jpg (or printer_snapshot_<UTC>.jpg if that exists)
plate snapshot --output my_photo.jpg    # explicit output path
plate snapshot --unique                 # saves printer_snapshot_20260724T191530Z.jpg
plate snapshot --unique --output cam.jpg  # saves cam_20260724T191530Z.jpg
plate snapshot --json                   # machine-readable result
```

Every `--json` response includes `captured_at` (ISO-8601 UTC timestamp) and `sha256` (hex digest of the JPEG bytes). Agents should compare these fields across captures to confirm a fresh frame was received before sending the image to a user. Without `--output`, an existing `printer_snapshot.jpg` is never replaced: the new capture gets a UTC timestamp in its name instead. An explicit `--output` replaces that file. `--unique` always adds the timestamp.

P1, A1 and A2L cameras are captured directly over TLS port 6000 — no extra software. X1, P2S, H2 and X2D cameras stream RTSP and need the Docker streamer, which is **opt-in** (`camera_allow_streamer` or `--allow-camera-streamer`) because it does not honour `cert_fingerprint`. A failed direct grab aborts unless you opt in. The H2 series (H2S, H2D, H2D Pro, H2C) also needs **LAN Only Liveview** turned on in the printer's LAN settings, or the camera does not answer. `plate` passes the access code to the streamer container as the `PRINTER_ACCESS_CODE` environment variable and never on the command line, so it does not show in the process list. `docker inspect` on that container still shows the value, so treat the Docker daemon as trusted. `camera_port` defaults to loopback-only (`127.0.0.1:1985:1984`); set it to `0.0.0.0:1985:1984` only if you deliberately want the unauthenticated feed on the LAN.

## Global flags

| Flag | Description |
|------|-------------|
| `--json` | Emit JSON for commands that support it; may appear before or after the subcommand |
| `--printer NAME` | Target a named printer profile from `config.json` (falls back to `PLATE_PRINTER`, then `default_printer`); may appear before or after the subcommand |
| `--sim` | Simulation mode (no real printer) |
| `--max-download-mb` | Cap URL download and ZIP extraction size (default 2048 MB); accepted by `job`, `send`, and `download` |
| `--allow-private-ips` | Allow downloads that resolve to private/loopback addresses (default: deny). CLI-only, not sticky config |
| `--network-timeout` / `--slicer-timeout` / `--command-timeout` / `--upload-timeout` | Bound long operations (see [docs/api.md](https://github.com/DLANSAMA/platecli/blob/main/docs/api.md)) |

## Slicing & AMS

`slice` accepts common mesh formats in the precedence order STL > STEP/STP > OBJ > 3MF > G-code. It decides which way up the model prints, and shows you, before OrcaSlicer runs; see [Orientation](#orientation-how-the-model-sits-on-the-plate). The result is written as `<name>_sliced.3mf` for an STL, and as `<name>_<type>_sliced.3mf` for any other source (`part_step_sliced.3mf`, `part_3mf_x2_sliced.3mf` with `--copies 2`), so `part.stl` and `part.step` do not overwrite each other. `--filament` matches whole words, so `PET` does not pick a PETG profile. A bare material such as `PLA` or `PETG` means its Basic profile; a name that fits several different profiles (`TPU`) is refused with the choices listed. `--quality` takes a layer height in steps of 0.01 mm (`0.125` is refused, not rounded). If `--copies` does not fit on one plate, the slice says how many plates it made, because a print runs one plate at a time. When mapping filaments to AMS slots, mapping arguments take zero-or-positive slot indexes.

To decide that mapping, read what is actually loaded first: `plate status`
shows each AMS unit's trays (filament type, colour, and remaining %), labelled the way the printer and Bambu Studio label them (`AMS A`, trays `A1` to `A4`), and
`status --json` includes a normalized `ams` block agents can consume directly:

```json
"ams": {
  "active_tray": 1,
  "units": [
    {"id": 0, "humidity": 4, "temp": 28.5, "trays": [
      {"slot": 0, "type": "PLA",  "color": "F2F2F2", "remain": 80, "empty": false, "active": false},
      {"slot": 1, "type": "PETG", "color": "0A0AC8", "remain": 55, "empty": false, "active": true},
      {"slot": 2, "type": null,   "color": null,     "remain": null, "empty": true,  "active": false}
    ]}
  ]
}
```

`ams` is `null` on printers without an AMS. `active` marks the currently loaded
tray (absolute index `unit * 4 + slot`); feed the `slot` indexes to
`--ams-mapping` when printing with `--use-ams`.

### Controlling the AMS directly

`plate ams` is a command group over the same data and the AMS control commands
the printer accepts:

```bash
plate ams status                    # the tray view, standalone
plate ams set --slot 1 --type PLA --color F55A74FF \
    --nozzle-temp-min 190 --nozzle-temp-max 240
plate ams change --slot 2 --temp 230 --confirm
plate ams retry-load --confirm      # runout recovery: auto-match a backup spool
```

`ams set` edits a slot's filament identity (type, colour, nozzle-temperature
window) — the same thing Bambu Studio's slot editor does when a spool is
re-labelled or a colour is renamed. It is metadata only: the printer reads it
the next time that slot feeds, and no filament moves, so it needs no
`--confirm`. The firmware needs the filament profile code with the identity:
`--tray-info-idx GFA01` is Bambu PLA Matte, `GFA00` PLA Basic, `GFG02` PETG HF,
`GFA05` PLA Silk — the `filament_id` shown in Bambu Studio's filament profile.
Without it the A1 (01.05.00.00) silently ignores the setting.

`ams change` tells the printer to feed another slot (the `ams_change_filament`
command Bambu Studio sends). Because filament moves it requires `--confirm`,
like pause/resume. `--temp` pre-heats the nozzle for the new filament; without
it the printer feeds at the nozzle's current target, and a target that is off or
below what the filament needs is refused, because feeding cold grinds it. If that
slot is already the active one, nothing is sent. On the tested A1
(01.05.00.00) the command was accepted while idle-printing could not be
exercised end-to-end; during a runout pause the firmware ignored it — the
A1's own pause screen is the reliable path for a mid-print switch after a
runout. `--slot` takes a tray label (`A1` to `D4`) or a flat index (0 to 15);
with an explicit `--unit` it is 0 to 3 within that unit. AMS HT units are refused for
now, the same as `--ams-mapping`, because how those commands number an AMS HT
tray is not known yet.

`ams retry-load --confirm` is the runout-recovery command: after a spool runs
out and the print pauses, it sends the `ams_control` `resume` action the
printer's own pause screen uses. The printer then **auto-matches a backup
spool** — same filament type, nearest colour — feeds it, and resumes printing;
the slot choice is the firmware's, not an argument. Verified live on the A1
with a BMCU (a community AMS Lite clone; the printer reports it as an AMS
Lite): a runout-paused print at 81% resumed on another slot's PLA and finished.
The `--json` payload reports `"resumed"` and `"applied"`, both true when the
read-back saw the print running again. If it does not, for example because no
backup spool matches, the command exits `6`. It is refused (exit `4`) unless the
printer is paused.

AMS commands get no MQTT acknowledgement, so plate verifies them by reading
the tray state back (`"applied": true` in the `--json` payload). When the change
never shows, the command exits `6`: it was sent, but check `plate ams status`.

These commands follow the shape Bambu Studio sends and are verified live on
the A1 + BMCU (a community AMS Lite clone; the printer reports it as an AMS
Lite) — other models and genuine AMS Lite hardware are believed to use the
same commands but have not run them. On the A1, an AMS Lite's trays appear in
`ams status` as the printer reports them.

## Orientation: how the model sits on the plate

Before OrcaSlicer runs, platecli decides which way up the model is printed, and
shows you before anything is sliced or sent. `slice`, `job`, `send` and
`plate go` all take the flags below.

**Default: `--orient auto`.** (The one switch is `DEFAULT_ORIENT_MODE` in `bambu_cli/constants.py`.)

- **`--orient auto`**: lays the model on its best face. Faces are ranked by how
  much down-facing surface would need support, then by height, by how much
  rests on the bed, and whether the centre of mass sits over it (a pose that
  would tip over ranks last). When the file's own pose is already the best,
  the file is sliced untouched.
- **`--orient keep`**: the pose the file was exported in, untouched. platecli
  still measures it; if the model rests on a point or an edge (a figurine
  exported upside down, a bracket standing on its rim), `slice` warns and names
  the face `auto` would use. If OrcaSlicer then fails, the error's
  `next_command` is that `--orient auto` slice.
- **`--face N`**: lays it on face *N* of the ranking `plate orient` prints
  (face 1 is what `auto` picks).
- **`--rotate AXIS=DEG`**: turns it about the plate's x, y or z axis, e.g.
  `--rotate x=90` or `--rotate z=45` to spin it on the plate. Repeat it; turns
  apply in order, after the face: the `--orient` mode's (the default above
  without one), `--face N`'s, or with `--orient keep` the file's own pose.

**You always see the pose.** In a terminal, `slice`, `job`, `send` and
`plate go` draw the model (from above and from the front, overhangs tinted
orange) before slicing, followed by one line: how tall it is and how much
rests on the bed. When auto turned the model from the file's pose, the line
says so, e.g. `Auto turned this model 90° about X … --orient keep slices it
as exported`. The picture needs a colour terminal; with `--json`, `NO_COLOR`,
`TERM=dumb` or output that is not a terminal it is left out, and the line
alone is logged. In `plate tui` the prepare screen shows the same pose before
you confirm. If auto cannot read a file (or a 3MF holds several objects, or the
file is over 64 MiB, counted unpacked for a 3MF), the model is sliced as exported and a warning says why.

```bash
plate orient bracket.stl              # draw the pose and rank the faces it can lie on
plate preview bracket.stl --face 2    # bracket_preview.png: that pose, plus every ranked face
plate slice bracket.stl --face 2 --rotate z=90
plate job bracket.stl --orient keep --confirm
```

`plate orient` draws the selected pose, prints one line per face (bed contact,
overhang, height, and whether it stands on its own), marks the face `auto`
would pick and the pose as exported, and ends with the `plate slice` flags for
the pose you are looking at. It takes the same flags, so you can try a pose
before slicing it. `plate preview` draws it into a PNG, with support-needing
surface tinted orange and a face that tips over labelled in red. It never replaces a file that is
already there: unless you name the file with `--output`, a taken name gets `-1`,
`-2`, and so on. Both speak
`--json` ([`orient.json`](schemas/orient.json),
[`preview.json`](schemas/preview.json)), and `slice`/`job` report the pose
they used as an `orientation` object: `mode`, `face`, `turned` (e.g.
`"90° about X"`), the `rotation` matrix, height and bed contact, and a
`warning` to pass on when there is one. For a picture in a `--json` workflow,
run `plate preview` with the same flags and read its `output` path.

In `plate tui`, Prepare draws the pose it sliced before you can confirm, and
`Ctrl-B` on the prepare screen changes it with the model in front of you: see
[Full-screen mode](#full-screen-mode-plate-tui).

What it applies to: STL, OBJ, STEP/STP (converted to STL first) and a 3MF that
holds one object and no G-code. For that 3MF only the object's placement
changes; its settings, paint and modifiers are copied byte for byte. Only the
object's model parts decide how it lies: modifiers, negative volumes and support
blockers or enforcers are left out of the measurement. **A
pre-sliced 3MF is never re-oriented**: the pose is baked into its G-code, so it
is sent as it is, and `--orient auto`, `--face` or `--rotate` on one is refused
before anything is sliced or uploaded. A 3MF with several objects can be
ranked but not turned; orient it in OrcaSlicer, or export the part you want as
STL.

platecli turns the model itself and hands OrcaSlicer a file already in the pose,
with OrcaSlicer's own auto-orient switched off (`--orient 0`), so the pose you
see is the pose that prints. (OrcaSlicer 2.3.1's `--rotate` flags crash it,
and it does not drop a 3MF object onto the bed.)

## Config reference

Config file location is platform-standard under the user config directory
(e.g. `~/.config/bambu/config.json` on Linux). Create/edit via `plate setup`
or manually.

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `printer_ip` | ✅ | — | Printer's LAN IP address |
| `serial` | ✅ | — | Printer serial number |
| `access_code_file` | ✅* | — | Path to file containing access code (**recommended**). A relative path is looked up next to `config.json`, never in the current directory |
| `access_code` | ✅* | — | Inline access code (**deprecated**; migrate with `plate setup --migrate-access-code`) |
| `cert_fingerprint` | recommended | — | SHA-256 of the printer TLS cert (no separators or colon form both accepted) |
| `insecure_tls` | no | `false` | Disable TLS verification (last resort; CLI warns when true) |
| `username` | no | `bblp` | MQTT username |
| `mqtt_port` | no | `8883` | MQTTS port |
| `model` / `printer_model` | for slicing and printing | — | Printer model key: `P1P`, `P1S`, `X1C`, `X1`, `X1E`, `A1`, `A1M`, `P2S`, `H2S`, `A2L`, `H2D`, `H2DPRO`, `H2C`, `X2D` (see [Supported printers](#supported-printers)). Dual-nozzle models cannot be sliced or printed to |
| `nozzle` / `nozzle_size` | no | `0.4` | Nozzle diameter string |
| `orca_slicer` | for slice | auto-detect | Path to OrcaSlicer binary |
| `profiles_dir` | for slice | auto-detect | Path to OrcaSlicer `profiles/BBL` directory |
| `camera_image` | no | `bambu_p1_streamer` | Docker image for the opt-in RTSP-camera streamer |
| `camera_container_name` | no | `bambu_camera` | Docker container name |
| `camera_port` | no | `127.0.0.1:1985:1984` | Docker publish mapping; loopback-only by default. Set to `0.0.0.0:1985:1984` to expose on the LAN (see [SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md)) |
| `camera_stream_url` | no | derived | Must be localhost if set; used for Docker frame fetch |
| `camera_allow_streamer` | no | `false` | Opt in to the unpinned Docker/RTSP streamer when the direct grab fails. Required for the RTSP-camera printers (X1, P2S, H2, X2D). Also available as `--allow-camera-streamer`. |
| `camera_direct_only` | no | `false` | When `true`, forbids the Docker streamer even if `camera_allow_streamer` is set. Does not imply TLS verification — combine with `cert_fingerprint`. |
| `printers` | no | — | Multi-printer object mapping profile names (e.g. `"office"`, `"garage"`) to per-printer settings (`printer_ip`, `serial`, `access_code_file`, `cert_fingerprint`, `model`, `nozzle`, etc.). Created automatically by `plate setup --printer <name>` |
| `default_printer` | no | — | Name of the default profile inside `printers` when `--printer` and `PLATE_PRINTER` are not set. Managed via `plate config use <name>` |
| Timeouts | no | package defaults | Optional `network_timeout`, `slicer_timeout`, `command_timeout`, `upload_timeout` (seconds) |

\* Either `access_code_file` or `access_code` is required. Inline `access_code` is deprecated and will be removed in a future release.

`allow_private_ips` is **not** a config key — use the CLI flag `--allow-private-ips` per invocation.

## Use with AI agents

`--json` is a global flag accepted by every command that produces structured output. Responses follow published JSON Schema files under [`docs/schemas/`](https://github.com/DLANSAMA/platecli/tree/main/docs/schemas/) — agents can validate against them or use them to understand the exact shape of each response.

`--sim` (simulation mode) replaces the real printer with a **canned** local stub — fixed status, files, and camera bytes. It is not a protocol test of MQTT/FTPS. Use it to develop agents and scripts without hardware.

Destructive and physical actions — starting a print, pausing or resuming a print, stopping a job, deleting a file, sending raw G-code, feeding AMS filament (`ams change`, `ams retry-load`), or removing a printer profile (`config remove`) — are gated behind an explicit `--confirm` flag. `print`, `stop`, `pause`, `resume`, `delete`, `gcode`, `ams change`, `ams retry-load`, and `config remove` refuse without it (exit code `5`, `"status": "confirmation_required"`) and leave the printer and config untouched. `job` / `send` without `--confirm` still download, slice, and upload, then exit `0` with `"status": "uploaded_not_printed"` — only the print step is withheld. Note this is a gate against accidents, not an authorization boundary: anything that can run `plate` can also pass `--confirm`. Raw G-code, and the G-code inside a sliced file, is also checked against the heater limits (350 °C nozzle, 150 °C bed, 65 °C chamber). A line that could be a heater command (`M104`, `M109`, `M140`, `M141`, `M190`, `M191`, even with split digits, signs or dots) is accepted only in the plain form, such as `M104 S220` or `M109 S250 T0`; any other spelling on such a line is refused, because printers read the odd forms differently. `plate gcode` takes one line per call.

```bash
# Inspect printer state without hardware
plate --sim status --json

# Full pipeline. Without --confirm this still downloads, slices, and UPLOADS
# (exit 0, "uploaded_not_printed"); with it, the print starts.
plate job <url> --json --confirm
```

To make sure the run is the one you reviewed, review a dry run and pass its fingerprint back:

```bash
plate job model.3mf --dry-run --json          # note "plan_fingerprint" in the output
plate job model.3mf --json --confirm --expect-plan <plan_fingerprint>
```

If the file, the printer, its nozzle, the slicer or any slicing or print option changed in between, the second command exits `5` before it downloads, slices, uploads or prints. A URL is bound to the URL, not to what it serves later.

## Features in depth

- **Jobs & URL support** — Use `job` when an agent or user gives either a direct download link or a local file path. It handles everything in one shot.
- **Model-site links are handed back** — platecli does not download from Printables, MakerWorld, Thingiverse, Thangs, Cults, MyMiniFactory or Creality Cloud (or any subdomain of them), and never sends them a request. `download`, `job` and `send` (also with `--dry-run` or `--list-files`) stop before any network access with exit `5` and `"detail": {"cause": "manual_download_required", "site": ..., "page_url": ...}`. Open the page in your browser, download the file there, and run `plate job <path of the downloaded file>`. A redirect that lands on one of these sites is refused the same way. Check the model's licence on its page before printing, remixing, redistributing or selling.
- **Honest, polite downloads** — a download from a direct link sends one identifying `User-Agent`, `platecli/<version> (+https://github.com/DLANSAMA/platecli)`, on every request and every redirect, and no browser-style headers. It keeps at least one second between requests to the same host and honors `Retry-After` on a 503. A 401, 403 or 429 is a refusal: platecli does not retry or try another way, and says so (a 429 shows the `Retry-After` value when the server sent one). An address that answers with a web page is refused with "the address is a web page, not a file"; platecli does not read pages for links. A redirect from https to http is refused. Private and loopback addresses stay blocked on every hop unless you pass `--allow-private-ips`.
- **Download deadline** — a whole download may take at most the 60 second download timeout plus the time the size limit needs at 128 KiB/s. With the default 2048 MB limit that is about 4.7 hours; with `--max-download-mb 100` it is about 13 minutes. A server that is slower fails with exit `2` and `"detail": {"cause": "download_deadline"}`, and the partial file is removed.
- **Safe extraction** — ZIP archives containing model files are fully supported. Existing files are kept safe by creating a numbered sibling such as `model-1.stl`. URL downloads and ZIP extraction have a 2048 MB safety limit, adjustable via `--max-download-mb`.
- **Modularity** — Run steps individually using `download`, `slice`, `upload`, or `print`.
- **Safety first** — `print`, `pause`, `resume`, `stop`, `delete`, `ams change`, `ams retry-load`, raw `gcode`, and `config remove` refuse without `--confirm` (exit code `5`). `job` / `send` without `--confirm` still upload and exit `0` with `"status": "uploaded_not_printed"`; only the print step is withheld.
- **TLS pinning** — Pin the printer’s self-signed cert with `cert_fingerprint` (setup/doctor can capture it). Prefer this over `insecure_tls`.
- **SSRF-hardened downloads** — Private/loopback targets are refused unless you pass `--allow-private-ips` for that invocation.
- **Diagnostics** — Network, FTPS, and MQTT health checking with `doctor` and `preflight`.
- **Agent JSON** — Structured `--json` output with published schemas under `docs/schemas/`.

## Installing from source

```bash
pip install .
# or: uv sync
```

## Support matrix

OS × Python is what CI runs. Printers: the P1P and P1S are tested on real hardware and a contributor has printed on an A1; everything else is best-effort. The full table (including camera caveats and firmware) lives in [docs/api.md](api.md#support-matrix).

## Project layout

- `bambu_cli/` — Runtime package used by the installed command (`plate`).
- `scripts/bambu.py` — Compatibility wrapper for direct script usage without installing.
- `tests/` — Unit, contract, security-marker, and smoke tests.
- `docs/` — User guide, troubleshooting, API reference, JSON schemas, and contributor docs.

## Documentation map

### Ships with the PyPI sdist (and on GitHub)

| Doc | Audience |
|-----|----------|
| [AGENTS.md](https://github.com/DLANSAMA/platecli/blob/main/AGENTS.md) | Agents and automation (architecture, safety) |
| [docs/api.md](https://github.com/DLANSAMA/platecli/blob/main/docs/api.md) | JSON contracts, support matrix, and stability policy |
| [docs/troubleshooting.md](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md) | Symptom-keyed fixes for connection, slicing, and camera errors |
| [docs/schemas/](https://github.com/DLANSAMA/platecli/tree/main/docs/schemas/) | Machine-checkable JSON Schema files |
| [SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md) | Threat model, reporting, known limitations |
| [CHANGELOG.md](https://github.com/DLANSAMA/platecli/blob/main/CHANGELOG.md) | Release notes |

Wheels contain **runtime code only** (no docs).

### GitHub / contributor only (not in PyPI packages)

| Doc | Audience |
|-----|----------|
| [CONTRIBUTING.md](https://github.com/DLANSAMA/platecli/blob/main/CONTRIBUTING.md) | Dev setup, tests, releases |
| [docs/quality-roadmap.md](https://github.com/DLANSAMA/platecli/blob/main/docs/quality-roadmap.md) | Test and coverage numbers, quality scoreboard, what is left before 1.0 |
| [docs/live-printer-smoke.md](https://github.com/DLANSAMA/platecli/blob/main/docs/live-printer-smoke.md) | Opt-in real-printer harness |
| [docs/mutation-baseline.md](https://github.com/DLANSAMA/platecli/blob/main/docs/mutation-baseline.md) | Mutation testing scope and floor |
