<div align="center">

# platecli

### Print from your terminal — no cloud required

[![CI](https://github.com/DLANSAMA/platecli/actions/workflows/ci.yml/badge.svg)](https://github.com/DLANSAMA/platecli/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/platecli)](https://pypi.org/project/platecli/)
[![Python versions](https://img.shields.io/pypi/pyversions/platecli)](https://pypi.org/project/platecli/)
[![Downloads](https://static.pepy.tech/badge/platecli)](https://pepy.tech/projects/platecli)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Tests](https://img.shields.io/badge/tests-5926%20passing-brightgreen)](#quality)
[![Coverage](https://img.shields.io/badge/coverage-98.1%25-brightgreen)](#quality)

[Install](#install) · [Print something](#print-something) · [Try it without a printer](#try-it-in-30-seconds) · [User guide](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md) · [Troubleshooting](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md) · [For scripts and agents](#scripts-and-agents)

</div>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/demo-dark.gif">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/demo-light.gif">
  <img alt="platecli demo: printer status with AMS trays, terminal orientation preview, and local slicing" src="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/demo-dark.gif">
</picture>

Point `plate` at a model file or a direct link, get a physical print. `plate` fetches the file, lays it on its best face, slices it with OrcaSlicer, and sends it to your Bambu Lab printer — one guided command. Printer traffic stays on your local network. No cloud account, no telemetry. Runs on **Linux, macOS, and Windows**, driven by hand or by AI agents.

```text
model URL or file  →  download  →  orient & slice (OrcaSlicer)  →  upload  →  print
                            one command:  plate go
```

**Who it's for**

- **Makers who live in a terminal** — print without opening a slicer GUI or signing in to Bambu's cloud.
- **Homelab and print-farm tinkerers** — every step is a scriptable subcommand with real exit codes.
- **Scripts and AI agents** — `--json` output against [published JSON Schemas](https://github.com/DLANSAMA/platecli/tree/main/docs/schemas/), plus a `--sim` fake printer for building a pipeline with no hardware.
- **Anyone on a locked-down network** — printer traffic stays on your LAN; no account, no daemon. `plate` sends nothing to the internet by itself. The one exception is a download from a link you give it: `plate` asks that address (and any address it redirects to; a busy server may be asked again after a pause) for the file, and sends the User-Agent `platecli/<version> (+https://github.com/DLANSAMA/platecli)`. Give it a local file and nothing goes out. The opt-in camera streamer is run by Docker, which pulls its image the first time if you do not have it.

**Supported printers:** `plate` slices and prints for the P1P, P1S, X1, X1C, X1E, A1, A1 mini, P2S, H2S and A2L. For the dual-nozzle printers (H2D, H2D Pro, H2C and X2D) it only monitors and uploads: `status`, `doctor`, `upload` and `snapshot` work, but slicing and starting a print are refused, because dual-nozzle jobs need a per-nozzle AMS mapping that `plate` does not build yet. The **P1P and P1S** have run `plate`, and a contributor has printed with it on an **A1**; every other model is set up from OrcaSlicer's profiles and from open-source clients, not from hardware, so please [open an issue](https://github.com/DLANSAMA/platecli/issues) with what you hit. The 2025 printers (P2S, H2S, A2L, H2D, H2D Pro, H2C, X2D) need **OrcaSlicer 2.5 or newer**. `plate snapshot` reads the P1, A1 and A2L cameras directly; the X1, P2S, H2 and X2D cameras need an opt-in local Docker streamer (see the [user guide](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md)).

## Install

**Requirements:** Python 3.10+, and [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer/releases) installed locally. OrcaSlicer is a **second slicer app, not Bambu Studio**, and `plate` cannot slice without it: `plate go`, `plate job` and `plate slice` run it, while `download`, `status`, `upload` and `print` do not need it. `plate setup` finds the usual install locations for you, and `plate preflight` tells you if it can't. The OrcaSlicer releases slicing is tested with are listed in the [manual](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md#supported-versions); a release whose profiles `plate` cannot read yet is refused with the newest version that works, rather than sliced with the wrong settings.

```bash
winget install --id SoftFever.OrcaSlicer          # Windows
brew install --cask orcaslicer                    # macOS
```

On Linux, download the AppImage from the [releases page](https://github.com/OrcaSlicer/OrcaSlicer/releases) and extract it; the [manual](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md#orcaslicer) has the four commands. The Flatpak build is not supported yet.

Then install `plate`:

```bash
pipx install platecli
# or
uv tool install platecli
# or
pip install platecli
```

<sub>Previously published on PyPI as `bambu-local-cli` (yanked). The project is now `platecli`; the installed command is `plate`.</sub>

## Print something

Five steps, no flags to learn:

1. **Install OrcaSlicer** (see [Install](#install)). `plate` runs it to slice; it is a second slicer app, not Bambu Studio.
2. **Turn on LAN mode** on the printer's touchscreen and note the **IP address**, **serial number**, and **LAN access code** shown next to it. The access code is *not* your Bambu account password, and it changes every time LAN mode is toggled or the printer is factory-reset — re-run `plate setup` if it stops connecting.
3. **If the printer asks for it, turn on Developer Mode.** On a printer whose firmware has Bambu's authorization control, `plate` can read status over the LAN but its prints and controls are refused until you turn on **LAN Only Mode** and then **Developer Mode** on the printer's screen. The cost: the printer leaves Bambu's cloud, so the Bambu Handy app and cloud printing stop working until you turn LAN Only Mode off again. `plate status` and `plate doctor` tell you when this is the problem (see [Troubleshooting](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md#a-print-is-refused-with-verify-failed-or-print-starts-time-out-developer-mode)).
4. **`plate setup`** asks for those three values and finds OrcaSlicer for you. `plate doctor` then checks the connection end to end (optional).
5. **`plate go`** — paste a direct model link (or a local file), pick a material and quality, look at the time and filament estimate, and say yes. Plain `plate` in a terminal opens the same wizard.

```bash
plate setup
plate doctor    # optional: verify the connection end to end
plate go        # or: plate go "https://example.com/files/benchy.stl"
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/doctor-dark.gif">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/doctor-light.gif">
  <img alt="plate doctor: config, MQTT, and FTPS health checks with TLS-pin verification against a real printer" src="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/doctor-dark.gif">
</picture>

The wizard asks for a source, confirms the printer, offers material and quality presets and one supports question, then shows a time and filament preview before the final confirm. If your printer has an AMS, the material step defaults to whatever filament is loaded. Declining the final question offers upload-only, and cancelling keeps the sliced file.

### Without the wizard: `plate job`

`plate go` needs an interactive terminal. Everything it asks maps to a flag on `plate job`, which runs the same `download` → `slice` → `upload` → `print` pipeline in one shot:

```bash
plate job "https://example.com/files/benchy.stl" --confirm
```

`plate` does not download from model-sharing sites such as Printables, MakerWorld, Thingiverse, Thangs, Cults, MyMiniFactory or Creality Cloud. Give it one of their links and it stops before any request: open the page in your browser, download the file there, then run `plate job <path of the downloaded file>`. In `plate go` and the TUI it offers to open the page for you, then asks for the path of the file.

`--confirm` is what starts the print. **Without it, `job` / `send` still download, slice, and upload the file to the printer** — they exit `0` with `"status": "uploaded_not_printed"`, and the file sits on the printer unstarted. The commands that act on the printer directly or delete a profile are stricter: `print`, `stop`, `pause`, `resume`, `gcode`, `delete`, `ams change`, `ams retry-load`, and `config remove` refuse without `--confirm` (exit code `5`) and do nothing. (`light` and `ams set` are exempt; an LED and a slot's label metadata are not physical actions.)

### Multiple printers

Manage more than one printer in `config.json` (stored under `printers` with an optional `default_printer`) using `plate setup --printer <name>` and `plate config`:

```bash
plate setup --printer office               # add or update a named profile
plate config list                          # list profiles and the active default_printer
plate config use office                    # set default_printer
plate status --printer garage              # target a specific printer for one command
PLATE_PRINTER=garage plate status          # or target via environment variable
plate config show --printer garage         # inspect one redacted profile (or omit --printer for all)
plate config validate                      # validate all profiles (or pass --printer <name>)
plate config remove garage --confirm       # remove a profile (requires --confirm)
```

## Try it in 30 seconds

No printer yet, or OrcaSlicer not installed yet? Simulation mode fakes a printer so you can look around right away — it needs neither. (A real print still needs both; see [Print something](#print-something).)

```bash
plate --sim status
```

```
🖨️  Bambu Printer Status
   State: IDLE
   Bed: 25°C / 0°C
   Nozzle: 25°C / 0°C
   Fan: 0 | WiFi: -42dBm
   AMS:
     AMS A (humidity 5, 26.0°C)
       ▶ A1: PLA #F2F2F2 | 90%
         A2: PETG #0A0AC8 | 60%
         A3: empty
         A4: TPU #000000 | 45%
```

<sub>Timestamps and log-level prefixes trimmed for brevity.</sub>

## Watch the printer

`plate status --monitor` follows a print with a progress bar until it finishes. For a full-screen dashboard, install the optional `[tui]` extra:

```bash
pipx install 'platecli[tui]'    # or: uv tool install 'platecli[tui]' / pip install 'platecli[tui]'
plate tui                       # or: plate tui --sim to explore it without a printer
```

<sub>Install the extra the same way you installed `plate`; a `pip install` into your shell's Python does not reach a `pipx` / `uv tool` environment. Already installed without it? `pipx install --force 'platecli[tui]'` (or `pipx inject platecli textual`).</sub>

`plate tui` shows the job in large type (percent, time left and finish time, layer, feeding tray), the nozzle and bed with their recent history, and the AMS trays (A1–A4 / B1–B4) in each filament's own colour. It can follow a print to completion, and it can start one through the same prepare-and-confirm flow as the wizard, including a terminal preview of the sliced pose and an interactive orientation editor (`Ctrl-B`).

It shares its slicing and job code with `plate go`, so the two cannot drift, and every safety rule holds: a print only starts from the confirm dialog, cancelling keeps the sliced file, and leaving the monitor never stops a print. Textual is never a required dependency, so `plate go` keeps working over SSH, on dumb terminals, and with screen readers.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/tui-dark.gif">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/tui-light.gif">
  <img alt="plate tui: live dashboard with AMS filament cards, two-column prepare screen, interactive orientation editor on a 3DBenchy, and the sliced result with its pose drawing, time and filament estimate" src="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/tui-dark.gif">
</picture>
</p>

## Orient before you slice

`slice`, `job`, `send` and `plate go` lay STL, OBJ, STEP and unsliced 3MF models on their best face automatically (ranked by overhang, height, bed contact and stability) and draw the pose in your terminal before anything is sliced or sent. Pre-sliced 3MFs are never re-oriented. Override with `--orient keep` (as exported), `--face N`, or repeatable `--rotate x=90` / `--rotate z=45`, or inspect a model first with `plate orient` (terminal ranking) and `plate preview` (a PNG of the chosen pose and every ranked face):

```bash
plate download "https://example.com/files/3dbenchy.stl" --output .   # saves 3dbenchy.stl
plate orient 3dbenchy.stl                 # rank faces + draw pose in the terminal
plate preview 3dbenchy.stl                # write 3dbenchy_preview.png
plate slice 3dbenchy.stl --rotate z=45    # slice it turned 45° on the bed
```

<p align="center">
  <img alt="plate preview contact sheet: chosen pose from above and from the front alongside every ranked face with stability warnings" src="https://raw.githubusercontent.com/DLANSAMA/platecli/main/docs/preview.png">
</p>

## Scripts and agents

Every command except the two interactive ones emits machine-readable `--json` output backed by published [JSON Schemas](https://github.com/DLANSAMA/platecli/tree/main/docs/schemas/), and `--sim` provides a canned printer (not a protocol test) for development without hardware.

For review-then-run workflows, `job` / `send` emit a SHA-256 `plan_fingerprint` covering the printer, the slicer and profile folder, the source, local file bytes, and every slicing and print option. Pass it back with `--expect-plan` and the run refuses to start if anything changed:

```bash
plate job 3dbenchy.stl --dry-run --json                              # review plan_fingerprint
plate job 3dbenchy.stl --json --confirm --expect-plan <fingerprint>  # exits 5 if anything changed
```

`go` and `tui` are for people only: they refuse `--json` and a non-TTY stdin with exit `5`. `plate job <url> --confirm` is the machine path and does the same work.

`--confirm` is a gate against *accidents* (a typo, a truncated argument list, a replayed read-only command), not an authorization boundary: `plate` cannot tell your `--confirm` from an agent's, so sandbox agents accordingly. [AGENTS.md](https://github.com/DLANSAMA/platecli/blob/main/AGENTS.md) has the full agent guide, and [docs/api.md](https://github.com/DLANSAMA/platecli/blob/main/docs/api.md) the JSON contracts and stability policy.

## Security

`plate` talks straight to the printer over your LAN. Printer connections use TLS certificate pinning; model downloads are guarded against SSRF and archive extraction is size-capped; raw G-code and pre-sliced files are checked against heater limits; and `plate` never resends a printer command by itself: when the printer does not answer, it says the command may have run and leaves the next step to you. The threat model, reporting channel and known limitations are in [SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md).

## Quality

5,926 passing tests (unit, contract, property-based with Hypothesis, and Textual pilot tests) at 98.08% line and branch coverage, with CI failing the build below 92%. Error-handling lines are not excluded from coverage. CI runs on Linux, macOS and Windows on Python 3.10, 3.12 and 3.14, with `ruff`, `mypy`, `bandit`, `pip-audit`, import-layer and schema-drift checks all blocking, and every run installs the built wheel and sdist and runs the CLI from them. Safety-critical modules are also mutation-tested, catching 93.0% of injected faults against a floor of 90%.

## How it compares

The cloud-free Bambu ecosystem is in good shape, and for many people one of these is the better answer:

| Project | What it is | Reach for it when |
|---|---|---|
| [Bambuddy](https://github.com/maziggy/bambuddy) | Self-hosted web command center, from a single printer up to a print farm | You want a dashboard, a print farm, or a full cloud replacement |
| [ha-bambulab](https://github.com/greghesp/ha-bambulab) | The Home Assistant integration: sensors, cameras, automations | Your printer should be part of your smart home |
| [bambulabs_api](https://github.com/BambuTools/bambulabs_api) / [pybambu](https://github.com/greghesp/pybambu) | Python libraries for the printer protocols | You're writing your own application, not running a tool |
| [davglass/bambu-cli](https://github.com/davglass/bambu-cli) | A Node.js CLI (archived; an unrelated project with a similar name) | You live in Node and don't need an actively maintained tool |
| **platecli** | A Python CLI for the whole pipeline | You want one command from a model link to a finished print, scriptable and cloud-free |

## Documentation

- **[User guide](https://github.com/DLANSAMA/platecli/blob/main/docs/manual.md)** — setup, config reference, slicing and AMS mapping, print monitoring, and every flag
- **[Troubleshooting](https://github.com/DLANSAMA/platecli/blob/main/docs/troubleshooting.md)** — keyed by the error message you actually saw
- [AGENTS.md](https://github.com/DLANSAMA/platecli/blob/main/AGENTS.md) — architecture and safety notes for agents and automation
- [docs/api.md](https://github.com/DLANSAMA/platecli/blob/main/docs/api.md) — JSON contracts, support matrix, and stability policy
- [docs/schemas/](https://github.com/DLANSAMA/platecli/tree/main/docs/schemas/) — JSON Schema files for every `--json` payload
- [SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md) — threat model, reporting, known limitations
- [CHANGELOG.md](https://github.com/DLANSAMA/platecli/blob/main/CHANGELOG.md) — release notes
- [CONTRIBUTING.md](https://github.com/DLANSAMA/platecli/blob/main/CONTRIBUTING.md) — dev setup, tests, releases
- [Discussions](https://github.com/DLANSAMA/platecli/discussions) — questions and show-and-tell

## Before you print unattended

`plate` can start a print with nobody standing at the machine, which is the point and also the risk. An FDM printer is a hot, moving appliance: a failed print can jam, spaghetti, damage the hotend, or in rare cases start a fire. Keep the printer in view of a person or a camera, don't start long jobs overnight or in an empty house, and leave your printer's own firmware safety features on. `plate` uploads a job and starts it; it does not watch for failures and will not stop a print that is going wrong. What the machine does is your responsibility.

## Status and support

**Beta, pre-1.0.** APIs and config keys follow the stability policy in [docs/api.md](https://github.com/DLANSAMA/platecli/blob/main/docs/api.md). The current release is whatever the PyPI badge above shows; `plate --version` reports the copy you have installed.

platecli is built and maintained by **[Dylan Reed](https://github.com/DLANSAMA)** in spare time. Bug reports and pull requests are welcome: [open an issue](https://github.com/DLANSAMA/platecli/issues) with your `plate doctor` output attached. There is no response-time guarantee, and feature requests may be declined to keep the tool small and local-only. Questions go to [Discussions](https://github.com/DLANSAMA/platecli/discussions), security reports to the channel in [SECURITY.md](https://github.com/DLANSAMA/platecli/blob/main/SECURITY.md), and work enquiries to <reedworks.sc@gmail.com>.

> **Disclaimer:** platecli is an unofficial, community-developed tool. It is not affiliated with, endorsed by, or supported by Bambu Lab. "Bambu Lab" and product names are trademarks of their respective owners, used here only to describe compatibility. The printer protocols (MQTT/FTPS) are reverse-engineered; a firmware update may break functionality without warning — run `plate doctor` after printer updates.

## License

MIT © 2026 Dylan Reed. See [LICENSE](https://github.com/DLANSAMA/platecli/blob/main/LICENSE).
