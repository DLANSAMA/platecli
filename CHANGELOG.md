# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [0.8.0] - 2026-12-16

### Behaviour changes to check before upgrading

- **A print is started only on a printer that is ready.** `print` (and its dry run) and
  `job --confirm` read the printer first. In any state but `IDLE`, `FINISH`, `FAILED` or `STOP`
  they exit `4` with `detail.cause: "printer_busy"`; when the state cannot be read they exit `2`
  with `"printer_state_unknown"`. `job` checks before the upload as well.
- **`pause`, `resume`, `stop` and `light` succeed only when the printer shows the effect.** An
  acknowledgement alone used to count. Without the effect the command exits `6` with
  `"sent": true`, `"confirmed": false` and `null` for `paused` / `resumed` / `stopped` /
  `changed`. `gcode` exits `6` when the printer reports Developer Mode off.
- **`ams` results say what the printer reported.** `set`, `changed` and `resumed` now equal
  `applied` instead of always being `true`, and an effect the printer never shows exits `6`
  (`"sent": true`). `ams change` refuses to feed cold: `--temp`, or the
  nozzle's current target without it, must reach the tray's minimum (170 °C when it has none).
  It sends nothing when that tray is already active (`"changed": false`), and `ams retry-load`
  refuses (exit `4`) unless the printer is paused.
- **`status --monitor` exits with the print's outcome:** `4` after `FAILED` or `STOP`, or when a
  running print goes idle without finishing, `5` when you stop it with Ctrl-C, `2` when
  the connection is lost for 60 seconds or the printer goes silent. An old finished job no longer
  ends the stream at once: it waits 20 seconds for a print, and `terminal` gains `job_seen`.
- **`upload` and `delete` refuse when the printer's status cannot be read** (exit `4`), instead of
  going ahead; uploading a name that does not exist yet still works. `delete` also refuses the
  file being printed.
- **`doctor` writes the capabilities file only with `--output`,** and `chamber_light` comes only
  from the printer's own report (`null` when it reports no lights). A default `snapshot` no longer
  replaces an existing `printer_snapshot.jpg`; it saves under a timestamped name.
- **Slicing and starting a print need a printer model.** A missing model used to mean P1P. Now
  `slice`, `print` and any `job` that slices or prints exit `1` and show the command that sets it;
  `config validate`, `preflight` and `doctor` flag it.
- **Setup for a different printer resets the camera, port and pin settings of the old one** and
  lists them (`reset_keys`). The same serial at a new IP keeps them.
- **Non-interactive setup pins the printer's certificate** (3 second limit; a warning if the printer
  cannot be reached), shows the fingerprint, and stores an inline access code in a `0600` file
  instead of `config.json`.
- **A relative `access_code_file` is looked up next to `config.json`,** not in the current directory.
  `config remove` also deletes that profile's own access code file when nothing else uses it.
- **`plate` no longer downloads from model sites.** The Printables client and the web-page link
  finder are gone. A Printables, MakerWorld, Thingiverse, Thangs, Cults, MyMiniFactory or Creality
  Cloud link given to `download`, `job` or `send` exits `5` before any network access, with
  `detail.cause: "manual_download_required"`. `plate go` and the TUI offer to open the page in your
  browser and then ask for the downloaded file. Direct file links still work; an address that
  answers with a web page is refused. `file_list` loses `title`, and `source_kind` is `zip` or `file`.
- **Downloads identify themselves and take no for an answer.** Every request says
  `platecli/<version>` instead of naming a browser. 401, 403 and 429 are never retried, and a
  redirect from https to http is refused. A download also has an overall deadline: 60 seconds plus
  the size limit at 128 KiB/s (exit `2`, `detail.cause: "download_deadline"`), which also ends a
  read that is blocked; so does cancelling. A lost connection exits `2`, no longer `3`.
- **A heater line is accepted only in its plain form** (`M104 S220`, `M109 S250 T0`). Odd spellings,
  parentheses and a second command on a heater line are refused, and `plate gcode` refuses a line
  break inside one command.
- **Sliced files are named after the source type.** `part.stl` still gives `part_sliced.3mf`;
  `part.step` now gives `part_step_sliced.3mf`, so the two no longer overwrite each other.
- **`--filament` matches whole words.** `PET` no longer picks a PETG profile, and `PLA` or `PETG`
  means Bambu's Basic profile; `PLA+` is its own word. A name that fits several profiles is refused with the choices.
- **`--quality 0.125` is refused** instead of being rounded to 0.12 mm, and a `*_delta` temperature
  override must be between -350 and 0.
- **`plate preview` does not overwrite a picture whose name it picked itself;** the new one gets `-1`,
  `-2`. A file named with `--output` is still replaced.
- **Plan fingerprints from earlier versions no longer match.** `plan_fingerprint` now also covers
  the nozzle size, the slicer and the profile folder. A local source is hashed again before the
  upload and before the print, and a source that cannot be read gets no fingerprint.
- **`job --confirm` does not start a file that `--copies` spread over several plates.** It is
  uploaded, `plates` lists them, and the command exits `5`.
- **`setup` stops when `config.json` exists but cannot be opened** (exit `1`) instead of
  replacing it, and `config remove` deletes only the secret file `setup` made for that profile.
- **`job` does not start a print whose upload size it could not check** (exit `2`,
  `failed_step: "upload"`), and its summary gives `null` for files in a temporary folder that is
  already deleted. It gains `replaced`: whether the upload replaced a file of the same name.
- **`plate tui` shortcuts changed: single letters are gone.** `q`, `r`, `n`, `m`, `o` and `s`
  no longer do anything, and `?` only opens help in the file picker. Quit is `ctrl+q`; help is
  `F1` or `ctrl+g`; dashboard: `ctrl+r` refresh, `ctrl+n` new print, `ctrl+w` monitor, `ctrl+p`
  switch printer; prepare: `ctrl+r` AMS refresh, `ctrl+t` settings, `ctrl+b` orientation;
  settings: `ctrl+s` apply. The orientation keys (`f`/`F`, `x`/`y`/`z`, `[` `]`, `a`, `0`, `v`)
  only work while the model view has focus, and every action has a button. The command palette
  is off, so the theme can no longer be changed inside the TUI; use `TEXTUAL_THEME`.
- **An unrecognised `--quality` is now refused instead of slicing at 0.20 mm.** `slice` exits
  `5` with `failed_step: "validate"`, listing the valid choices and close matches
  (`valid_qualities`, `suggestions` in the JSON); `job` and `send` also refuse an invalid `--quality` at validation (`failed_step: "validate"`).
  `fine` is a new alias for 0.12 mm, and
  the value is trimmed and read case-insensitively. A filament directory with no profiles at all
  now exits `1` with `failed_step: "profiles"` instead of quietly using Bambu PLA Basic.
- **A chamber temperature override outside 0 to 65 °C is refused,** like the other temperature
  limits (exit `5`, `failed_step: "validate"`).
- **Untrusted G-code, archives and meshes are checked more strictly, so some files that worked
  are now refused.** Heater commands written as `M(c)104 S500`, `M+104`, `N 10 M104`,
  `T0 M104 S400` or after a byte-order mark are now found, and a heater line with unbalanced
  or nested parentheses is refused. A `.gcode` member over 256 MiB, `.gcode` totalling over
  512 MiB in one archive, or a 3MF over 1 GiB unpacked is refused. So is a 3MF whose components
  need over 100,000 visits or flatten past 2,000,000 triangles, and any STL, OBJ or 3MF with a
  NaN or infinite coordinate.
- **A `config.json` that exists but cannot be read now stops the command with exit `1`.** Before,
  `status` and `doctor` reported "Printer IP is not configured" and local commands such as
  `slice` fell back to a P1P with a 0.4 nozzle. The message names the file and the parse error
  and warns not to re-run `plate setup`, which would overwrite it.
- **Deterministic TLS failures now fail at once with their own error.** A pin mismatch, a failed
  certificate check or a handshake error on FTPS or MQTT exits `2` with `failed_step: "tls"` and
  `detail.transport`, `detail.reason` and `detail.cause`; `next_command` is `["doctor"]`. They
  are no longer retried, so `upload` and `files` stop waiting out the backoff, and a rejected
  FTPS login (530) is reported as an authentication error with exit `2`.
- **Print-start failures in `--json` now carry the real reason.** `print`, `print --dry-run` and
  `job --confirm` report `failed_step` `"print"` (or `"dry_run"`), `file`, `printed: false`, and
  `printer_error_code` with `printer_error_code_hex` when the printer sent one, instead of a
  generic "Command failed (exit N)". Known printer error codes also get a plain-language message.
- **New JSON fields and events, all additive.** `status` and status events gain `alerts` (code,
  source, severity, summary, hint, known), and the NDJSON monitor emits a line when a fault
  changes even if the state and percentage did not. `doctor` gains `slicer_ready` and
  `slicer_warning`. `slice` gains `quality`, `layer_height`, `process_profile` and
  `filament_profile`, and a failed slice may carry `slicer_output`. `config` gains `printer`,
  `default_printer`, `printers`, `removed` and `remaining_printers`; `setup` and
  `migrate-access-code` gain `printer`. `download`, `job` and `send` add a `file_list` envelope.
- **Downloaded file names with a `$` now get an underscore, and `$VAR` is no longer expanded in
  messages.** An untrusted name or archive member can no longer print the value of an
  environment variable in logs or JSON errors. `print`, `upload` and
  `delete` also refuse a remote file name containing `$`. Paths you type or put in
  `config.json` still expand `~` and `$VAR`.

### Added

- **`plate tui` can pause, resume, and stop a print, and toggle the chamber light.** On the dashboard
  and monitor, `alt+p` pauses or resumes, `alt+x` stops, and `alt+l` switches the light. Pause,
  resume, and stop always ask for confirmation first, and the dialog defaults to Cancel. On confirm
  the printer is read again: if it cannot be read, or the job ended, changed state or was replaced
  while the dialog was open, nothing is sent.
- **`plate ams` controls the AMS: status, filament settings, slot switch.** `plate ams status`
  shows the normalised tray view (the same shape `status --json` carries under `ams`): what
  filament is in which slot, what is active, and the external spool. `plate ams set --slot N
  --type PLA [--tray-info-idx GFA01] [--color F2F2F2] [--nozzle-temp-min 190 --nozzle-temp-max 240]`
  sends `ams_filament_setting` — the same edit Bambu Studio's slot editor does, so a re-labelled
  spool feeds with the right profile; it is metadata only and needs no `--confirm`. The firmware
  needs the profile code with the identity (`--tray-info-idx`, e.g. `GFA01` for Bambu PLA Matte):
  without it the tested A1 (01.05.00.00) silently ignores the setting.
  `plate ams change --slot N [--temp 230]` sends `ams_change_filament` and moves filament, so it
  needs `--confirm`. **`plate ams retry-load --confirm` is runout recovery**: after a spool runs out
  and the print pauses, it sends the `ams_control` `resume` action the printer's own pause screen
  uses — the printer auto-matches a backup spool (same filament type, nearest colour), feeds it, and
  resumes printing. AMS commands get no MQTT acknowledgement, so all of them verify by reading the
  printer's state back (`"applied"`; true means the effect was seen in the report). `--slot`
  takes a tray label (`A1` to `D4`) or a flat index (0 to 15); with an explicit `--unit` it is 0 to 3
  within that unit. Nozzle temperatures outside 0 to 350 °C are refused, and an unreachable printer
  is an error (exit `2`) rather than an empty view. AMS HT units are refused for now the way `--ams-mapping` is. Verified
  live on the A1 with a BMCU (a community AMS Lite clone reported as AMS Lite): `ams status`,
  `ams set` (with `--tray-info-idx`), and the full runout-recovery flow — a runout-paused print at
  81% auto-matched another slot's PLA on `ams retry-load` and resumed; a direct `ams_change_filament`
  slot command was ignored by the tested firmware in that paused state. Other models are believed to
  use the same commands but have not run them.
- **P2S, H2S and A2L can be sliced for and printed to; H2D, H2D Pro, H2C and X2D can be monitored and uploaded to.** One table of printers (`bambu_cli/printer_models.py`)
  now holds each model's OrcaSlicer names, nozzle count, camera type, print-start
  format and the OrcaSlicer release it needs; `plate setup`, `--model` help and the
  `preflight` / `doctor` camera notes read it. The 2025 printers need OrcaSlicer 2.5.0
  or newer, and `preflight` / `slice` say so when the machine profile is missing
  ("needs OrcaSlicer 2.5.0 or newer"). The P1P and P1S have run `plate`, and a contributor has
  printed with it on an A1: the rest comes from OrcaSlicer 2.5.2's profiles and the open-source
  ha-bambulab and Bambuddy clients, not from hardware. `--quality draft` picks the coarsest of the
  0.28 and 0.24 mm presets a model has (0.24 mm on the 2025 printers), and the 0.12
  and 0.16 mm presets are found by height under their 2025 names.
- **OrcaSlicer 2.5.3 is supported.** A real slice with the 2.5.3 Linux AppImage for the P1P
  and the P2S matched 2.5.2's G-code (only the `M73` progress markers and the time estimate
  changed), so `newest_supported_orca` is now `2.5.3`.
- **`plate status` and `plate doctor` report Developer Mode.** On a printer whose
  firmware has Bambu's authorization control, print starts and controls are refused
  until LAN Only Mode and Developer Mode are on. `status --json` and `doctor --json`
  gain `developer_mode` (`true`, `false` or `null` when the report carries no usable `fun`
  or `flag3`), and the human output warns when it is `false`. `doctor --json`
  also gains `reported_model`, and `doctor` warns when the printer names a different
  model from `config.json`. `doctor` reads a full status snapshot for these, falling back
  to its quick connectivity check only when the printer sends nothing but partial updates.
- **Status reads 2025 firmware.** Nozzle, bed and chamber temperatures that arrive
  packed under `device` are unpacked before the snapshot is checked, so `plate status`,
  `--monitor` and the held TUI session complete on those printers.
- **`config.json` can hold named printer profiles for several printers.** A `printers` object
  plus `default_printer` sits beside the shared top-level keys, and a flat single-printer file
  keeps working. `--printer NAME` (before or after the subcommand) or `PLATE_PRINTER` picks one,
  then `default_printer`, then a sole profile; an unknown name exits `1` and lists the choices.
  `plate setup --printer NAME` adds one (an existing flat printer is kept as `default`, each
  access code in its own `access_code_<name>` file), and `plate config list`, `use NAME` and
  `remove NAME --confirm` manage them. Without `--confirm`, `remove` changes nothing and exits
  `5` (`status: "confirmation_required"`); removing the default while two or more remain clears
  `default_printer`. Setup also stops writing a guessed `orca_slicer` or `profiles_dir` when
  it finds none. A suggested `next_command` keeps the `--printer` you gave.
- **`--ams-mapping` takes tray labels as well as numbers.** `A1` to `D4` (any case) and the flat
  indexes `0` to `15` both work for `print`, `job` and `send`. AMS HT labels are refused.
- **`--list-files` and `--file` for ZIP archives.** `download`, `job` and
  `send` list every supported file (`.stl`, `.step`, `.stp`, `.obj`, `.3mf`, `.gcode`) with its
  index, format and size. `--file` picks one by name, archive path or 1-based index, and is part
  of the `plan_fingerprint`. `plate go` and the TUI ask which file when there is more than one.
- **Plain-language explanations for printer faults.** `print_error` codes, HMS alerts and MQTT
  connect return codes are decoded offline into a summary and a recovery step. `status` lists
  active alerts, the monitor prints them as they change, and the TUI job panel shows them in
  place of "the printer's screen says why".
- **See and switch printers in the TUI and `plate go`.** The top bar shows the profile, model
  and address, and the confirm dialog repeats them. `ctrl+p` on the dashboard switches printer
  without restarting, and with several profiles and no default both ask which one to use.
- **`plate go` ends with one menu: print, upload, edit, save or cancel.** It defaults to cancel.
  `edit` changes material, quality, supports or orientation and slices again without
  downloading the model again; `save` moves the sliced file to the current folder; `cancel`
  removes it. Pre-sliced files get no `edit`.
- **Pick any loaded AMS tray as the filament source.** `plate go` lists the loaded trays and the
  external spool, and the TUI prepare screen has a Filament source selector filled from the
  AMS. `ctrl+r` re-reads the trays after a spool swap, and a refused print refreshes them.
- **Live progress and cancel in the TUI.** Downloading, slicing and uploading show a stage, a
  percentage and elapsed time with a Cancel button; `Esc` cancels in place and keeps what you
  typed. Cancelling stops OrcaSlicer's whole process tree and removes partial downloads.
- **The TUI monitor can be refreshed and tolerates a slow start.** `ctrl+r` re-reads the printer,
  the job panel shows when it last updated, and a print you just started is not reported as
  "over" while the printer still says idle or finished; it waits about ten polls. The
  dashboard also has New print, Monitor, Refresh and Help buttons.
- **`plate doctor` checks that OrcaSlicer is available, and `--sim` works without hardware.**
  A fourth stage warns with install steps when OrcaSlicer or its profiles are missing and still
  exits `0`. `plate --sim doctor` uses a synthetic config and does not probe port 990, and
  `plate --sim snapshot` says simulation has no camera and exits `2` with or without
  `--allow-camera-streamer`.
- **After `plate job` or `send` without `--confirm`, or with `--upload-only`, you get the exact
  `plate print ... --confirm` command.** File names are shell-quoted, and a print that fails
  after the upload prints its recovery hint and the `plate status` command.
- **A failed slice shows OrcaSlicer's own last lines.** Up to ten lines, cleaned of control
  characters, URL credentials and your home folder, go to stderr and into `slicer_output`.

### Changed

- **A dual-nozzle printer is refused before any work, with a plain message.** `plate slice`,
  `plate print`, and `job` / `send` with `--confirm` (without `--upload-only`) exit `1`
  with `failed_step: "config"` on the H2D, H2D Pro, H2C and X2D, before any download,
  slice or upload, because dual-nozzle jobs need a per-nozzle AMS mapping `plate` does
  not build. `--dry-run` predicts that refusal. A `job` / `send` without `--confirm` that
  has to slice is refused with `failed_step: "slice"`, also before any download, slice or
  upload and in `--dry-run` too. A `.3mf`, a ZIP holding a `.3mf`, and a URL whose path
  names no model file (such as an `?id=` link) are judged after the download
  or extraction instead, since their contents are unknown until then. Uploads still work, and `preflight` adds a
  non-fatal warning.
- **Print start on the 2025 printers uses `ftp:///model/<file>`** instead of
  `file:///sdcard/model/<file>`, with integer `auto_bed_leveling` and
  `extrude_cali_flag` and `vibration_cali` off. The P1, X1 and A1 payload is byte for
  byte what it was.
- **A print that fails because Developer Mode is off says so.** The print start
  exits `4` (`detail.cause: "developer_mode_off"`) when the printer rejects it with
  "verify failed", or when a report shows Developer Mode off and the printer sends no
  answer within about 2 seconds (a success acknowledgement that follows within that time still counts as success), instead of waiting out the acknowledgement timeout; a timeout adds a Developer
  Mode hint unless Developer Mode was seen on. Before uploading a print they will start,
  `plate go` and `plate tui` read the printer's status and stop there ("Not starting the
  print: Developer Mode is off...", sliced file kept) when it shows Developer Mode off, for
  AMS and external-spool prints alike; if that read fails or does not say, the print start
  itself catches it.
- **`plate status` names AMS trays like the TUI** (`AMS A`, `A1` to `A4`). The JSON is unchanged.
- **`plate gcode` and the pre-sliced file scan hold the chamber to 65 °C.** `M141` and
  `M191` above `MAX_CHAMBER_TEMP_C` are refused, and `B` on `M104` / `M109` is read as a temperature.
- **`plate setup` is more forgiving and checks as you go.** `--manual` skips printer discovery,
  and when discovery finds nothing setup warns that VLANs, VPNs and firewalls can block it and
  offers manual entry instead of exiting. IP address and serial number are validated when
  entered, and invalid answers, including a bad nozzle size, are asked again up to three times.
  An existing profile fills in its values and Enter keeps the saved access code. A changed
  certificate fingerprint asks `[y/N]` first.
- **Dual-nozzle printers get an upload-only flow in `plate go` and the TUI.** For the H2D, H2D
  Pro, H2C and X2D, both fail early on a model that needs slicing, skip the material, quality
  and supports questions, lock the slice controls with a stated reason and offer "Upload...".
  `preflight` and `config validate` no longer ask for OrcaSlicer when every profile is
  dual-nozzle.
- **OrcaSlicer is only needed once something has to be sliced.** `plate go` and the TUI stop at
  a local model that needs it, with install guidance, but print pre-sliced files without it.
  The slicer check in the TUI runs in the background, so the screen opens at once.
- **`plate status` reads better.** Progress, layer and time left show for paused and preparing
  prints, negative time is shown as 0, AMS sensors that report nothing are left out, a remaining
  value of -1 is hidden, and each classic AMS tray line ends with `[index N]` for `--slot`.
- **The TUI settings screen keeps Apply and Cancel in view.** `ctrl+s` applies, Enter in a
  field applies, and a half-typed override is added on Apply or flagged inline. Errors sit in a
  pinned banner that scrolls with the keyboard, and "Clear all" is now "Clear overrides".
- **The TUI is easier to use without a mouse or with low vision.** Focus is always visible and
  kept through busy, cancel and error states, there are no hidden tab stops, a long error in
  the results pane scrolls by keyboard, and the focused control changes shape as well as colour.
  Contrast is tested against WCAG 2.2 AA in both themes, and swatch labels use black or white.
- **`plate snapshot` skips the direct camera probe on models that only stream RTSP.** That is
  X1C, X1, X1E, P2S, H2S, H2D, H2D Pro, H2C and X2D. It now says so at once instead of waiting
  out the probe, and it reuses a good frame fetched while the streamer starts.
- **`--sim` preserves configured OrcaSlicer paths.** Simulation mode reads only `orca_slicer`
  and `profiles_dir` from `config.json` (falling back to auto-detection when missing or
  malformed) without exposing printer addresses, serials, or credentials, and never probes
  the camera.
- **Slicing caps `--copies` and improves preset resolution.** `--copies` rejects non-integer
  values and is capped at 1000 (`MAX_SLICER_COPIES`). Filament lookup prefers `@BBL <model>`
  presets over `@base` when available (while keeping explicit `@base` requests), resolves `/`
  in `inherits` names, discovers printer-specific filament subfolders in loose 2.5.x profile
  trees, and prunes stale unpacked profile caches.
- **Guided mDNS setup prompts for serial when omitted.** When an advertised mDNS name lacks a
  serial number, setup prompts for it instead of continuing without one; `preflight` also
  honors per-profile `profiles_dir` overrides and normalizes an empty `default_printer`.

### Fixed

- **Windows and Python 3.10 fixes.** Filament profiles whose parent name contains a `/` (such as
  Bambu Support For PA/PET) load on Windows, error messages there shorten the home folder to `~`,
  and a permanent redirect (308) is followed on Python 3.10.
- **A slice counts as good only with real plate G-code and no slicer error.** An OrcaSlicer error is
  now reported as itself instead of "stale output"; display messages from a machine without a
  desktop are ignored. `--copies` that spill onto more plates warn.
- **A small 3MF can no longer use a gigabyte of memory.** Vertices, objects and components are capped
  while the file is read, and a model part may be 256 MiB unpacked at most.
- **Auto-orient ignores modifiers, negative volumes and support parts,** and STL or OBJ files that
  start with a byte-order mark are read correctly.
- **The time and weight estimate** shows days and never rounds a small value down to zero.
- **Setup keeps a dated `0600` backup** before it replaces a changed or unreadable config, writes
  through a symlinked config instead of replacing the link, and leaves a valid config after the
  last profile is removed.
- **A file literally named `$x.stl` can be used,** and the TUI top bar says "Switching to <name>…"
  instead of showing the old printer's state while it switches.
- **A failed upload leaves the old file alone.** `upload` writes a temporary file, checks its size,
  then renames it onto the target; the old file used to be deleted first. When the printer refuses
  `SIZE`, the size is read from a directory listing. `upload --json` gains `replaced`, and a
  warning says when a file was replaced.
- **Only a "no such directory" reply selects the root storage layout;** permission and other errors
  are no longer remembered as one.
- **A print's answer is matched to the command that asked for it,** so an old error or another
  client's answer can no longer be reported as this print's result. An unanswered start now tells
  you to check the printer, in the CLI, the wizard and the TUI, where Start stays disabled.
- **Uploads, listing and print-start on A1-generation firmware.** The A1 has
  no `/model/` directory on its FTPS server at all — uploaded files live in
  the FTP root and the print command must reference them as `ftp:///<name>`
  (X1/P1 firmware keeps `/model/` and uses `file:///sdcard/model/<name>`).
  `plate` hardcoded the X1/P1 paths, so on an A1 every FTPS operation failed
  with a bare 550 and `plate upload` reported "Upload failed after 4
  attempts." The storage layout is now detected at connect time with a
  read-only `NLST /model/` probe — not by printer model — so unknown models
  and future firmware reshuffles keep working; `plate doctor` reports the
  detected layout, and `plate files` on a root-layout printer shows only
  print-ready files (the FTP root also holds system directories and OTA
  bundles). On the root layout the print url also carries the raw filename
  without percent-encoding: the A1 resolves the url path literally (it never
  decodes `%20`), so a file with a space in its name was accepted by the
  printer but never started (print_error `0x0500C010`, file not found).
- **`plate gcode "M104 S220 ; Set nozzle"` is no longer refused.** Words in a `;` comment
  are only checked for over-limit numbers glued to `S`, `R` or `B`; a comment such as
  `; S999` on a heater line is still refused.
- **`plate config show` no longer prints credentials in URLs.** `camera_stream_url` and any
  other `*_url` key lose a `user:password@` part and every query-string and fragment value
  (`?token=<redacted>`, names kept), in human and `--json` output.
- **AMS HT units are named and tracked.** A unit with id 128-135 shows as `AMS HT-A`
  (BambuStudio's name) instead of `128·1`, and its tray is marked active when it feeds.
  How a print command numbers an AMS HT tray is not known yet, so `--ams-mapping`
  refuses 128-135 with a message that says so, and `plate go` / `plate tui` neither feed
  from one nor offer its filament as detected.
- **A slice made with different inputs could be started from the TUI.** Editing the source,
  material, quality, supports, settings or orientation after slicing left Start print enabled
  for the old G-code. The result is now discarded, and the confirm step refuses one that no
  longer matches the form.
- **A large or hostile model could hang `plate preview`.** Coordinates around 1e8 or 1e20 made
  the bed grid loop run for ever; the grid is now bounded and non-finite input is refused.
- **The TUI no longer freezes when you quit or switch printer.** Quitting no longer waits on a
  slow or offline printer's connection, a dashboard or monitor poll fails after one try, a
  profile switch no longer blocks the dashboard, and a failed switch keeps your connection.
- **Opening Help over the monitor no longer leaves it polling,** and a screen cannot be opened
  twice or while a job is busy.
- **AMS state read-back and safety tolerances.** `plate ams` (`set`, `change`, `retry-load`)
  falls back to partial MQTT updates when verifying state after sending, and handles non-finite
  nozzle temperatures safely.
- **Download error reporting and cooperative cleanup.** `download --list-files` classifies HTTP,
  SSRF, and transport errors cleanly; cooperative download cancellation removes partial `.part`
  and temporary archive files; and archive extraction errors compact paths under `$HOME`.
- **Print-start ack boundary, FTPS TLS errors, and camera deadline.** Print-start handling
  inspects `developer_mode_off` and interrupted sessions cleanly on the timeout boundary,
  `download_file` classifies FTPS TLS errors via `classify_tls_error`, and camera frame
  acquisition enforces an overall wall-clock deadline.
- **TUI layout, theme redraw, and session cleanup.** The `103x24` Prepare pose preview fits
  alongside the vertical scrollbar, `OrientScreen` stacks cleanly below 80 columns and disables
  pose buttons on load error, `ModelView` redraws when the theme changes, and `MonitorService`
  reuses and closes its status session on unmount.
- **Slicer profile resolution, process cleanup, and 3MF estimate parsing.** Filament and process
  profile resolution now handles 0.2 mm and other non-0.4 mm nozzles, `orca.py` cleans up its
  Popen process group and decodes UTF-8 output incrementally, and 3MF metadata parsing handles
  multi-day (`Nd`) estimates and sorts plates numerically.
- **MQTT publish confirmation, FTPS upload fallback, and timeout forwarding.** `mqtt_session` and
  `mqtt_print` check `publish()` return codes and exceptions before marking commands sent and
  reset unconfirmed held sessions, `printer.py` falls back to a byte-0 upload on FTPS `REST` 5xx
  and cleans partial files on interrupt, and `print` / `job` forward `--network-timeout`,
  `--upload-timeout`, and `--command-timeout`.
- **Nullable AMS fields in status schemas.** `status.json` and `ams_status.json` accept `null`
  values for `type`, `color`, `remain`, `humidity`, `temp`, `active_tray`, and `external_tray`.
- **Config, preflight, setup, and access-code edge cases.** `config remove` promotes a sole
  remaining profile, `config list` ignores corrupt entries, `preflight` distinguishes empty `{}`
  configs, non-UTF-8 `access_code_file`, non-string `serial`, and normalized paths, non-interactive
  `setup` validates IPv4/IPv6/hostnames (`printer.local`) and mDNS `H2DPRO`/`H2DP`, and
  `migrate-access-code` handles CRLF and UTF-8 BOMs.
- **Download, snapshot, delete, and upload hardening.** `downloader` / `extract` update archive
  mode across redirects, reject junk or directory ZIP entries (`subdir\`, `foo/..`), and validate
  resolved URLs before parsing; `snapshot` validates warm-start HTTP status, JPEG framing, and
  host-port specs; `cmd_delete` rejects leading-`-` names; and `cmd_upload` clamps restarted
  progress.
- **Wizard, G-code limits, JSON redaction, and TUI screen fixes.** `plate go` and the TUI apply
  `display_safe` and sanitize whitespace-keyed profiles, `gcode_limits` rejects control
  characters, `jsonio` preserves `@` in bare queries, and TUI `PrepareScreen`, `OrientScreen`,
  `MonitorScreen`, and `PlateApp` fix race, cancel, and error recovery handling.
- **MQTT session locking, print-ack, monitor, FTPS, and camera reliability.** `MqttSession`
  publishes QoS-1 commands outside `_state_lock`, `mqtt_print` handles unrecognized `project_file` acks,
  `mqtt_monitor` tolerates transient reconnects, FTPS storage-layout probing fails fast on `530`
  auth errors with capped recovery timeouts, and camera acquisition resolves its frame deadline
  consistently.
- **Job flags, 3MF estimates, profile pruning, config lookup, and redaction fixes.** `job` /
  `send` align `--slicer-timeout`, `OperationControl`, and `--list-files` behavior, `estimate.py`
  strips trailing `;` metadata in headers and parses multi-filament weights, `packed_profiles.py` prunes atomically,
  `jsonio` closes split-userinfo leaks, `config.apply_config` aborts on explicit unknown
  profiles, and `printer.download_file` forwards `progress_callback`.

### Security

- **Heater limits can no longer be hidden in pre-sliced files.** Parenthesised comments, signed
  or spaced M codes, line numbers, extra words and a byte-order mark were all ways past the
  scan. Unmatched and nested parentheses are refused, and temperatures inside parenthesised
  comments are checked too.
- **Zip bombs and extreme 3MF files are bounded.** Decompressed bytes are counted as they are
  read, not trusted from headers, and corrupt streams become a clean error. Component trees and
  flattened triangle and vertex counts have a budget.
- **Untrusted text can no longer inject terminal codes or leak environment variables.** Names
  from downloads, `doctor` and printer replies are cleaned of control and
  bidirectional characters in every log line, and `$VAR` in a name is not expanded.
- **Redaction and capabilities JSON hardening.** `jsonio` scrubs split userinfo containing two
  or more slashes after a numeric prefix (`user:12/pa/ss@host`) without breaking `/@scope/pkg`
  paths, and `plate doctor` writes `printer_capabilities_*.json` with `allow_nan=False` and
  home-compacted paths.

### Performance

- **Faster start for most commands.** The command parser, the JSON contract classes, the
  printer, FTPS and MQTT clients, error tracebacks and the version lookup are loaded only when
  used, and `--version` and `--sim` skip more.
- **Faster orientation, previews and model loading in pure Python.** Face ranking prunes by
  direction and by position, poses and projections are cached, STL, OBJ and 3MF parsing and
  the software renderer do less work per triangle, and the TUI reuses one loaded model.
- **Less repeated work when slicing and printing.** A sliced 3MF is checked once, the
  fingerprint is only hashed when asked for, profile folders are only scanned with overrides,
  packed profiles unpack faster, and `doctor` and `print --dry-run` run their checks together
  over shared connections.

## [0.7.0] - 2026-12-02

### Agent safety

- **`job`/`send` now report a `plan_fingerprint` and can enforce it.** Every `job`/`send`
  envelope, dry-run included, carries a SHA-256 of what the run is about to do: the
  printer, the source, the content of a local source file, and every slicing and
  print-start option. Run `--dry-run`, review it, then pass the fingerprint back as
  `--expect-plan`; if anything changed the run exits `5` before it downloads, slices,
  uploads or prints. It proves the run is the one that was reviewed, not that a person
  reviewed it, and a URL source is bound to the URL, not the bytes it serves later.

### Added

- **`plate` slices with OrcaSlicer 2.5.** The 2.5 release builds ship the Bambu
  profiles packed in one file (`resources/profiles/BBL.opc`) instead of loose
  JSON, and their printer profiles take start and end G-code from included
  templates. `plate` reads the packed file, unpacks it once into your cache
  folder (`PLATE_CACHE_DIR` moves it) and applies the includes. `profiles_dir`
  stays the same `resources/profiles/BBL` folder. Tested with the 2.5.0, 2.5.1
  and 2.5.2 Linux AppImages; 2.3.1 slices exactly as before. A packed file in a
  format `plate` does not know is refused by `preflight` and `slice` ("This
  OrcaSlicer version is not supported yet", naming the newest version that
  works; `slice --json` carries `failed_step: "profiles"` and
  `newest_supported_orca`). It is never sliced with generic start G-code.
- **Models are laid on their best face before slicing, and you see it.**
  `slice`, `job`, `send` and `plate go` orient STL, OBJ, STEP and unsliced
  3MF models automatically, draw the pose in the terminal before anything is
  sliced or sent, and say when they turned it ("Auto turned this model 90°
  about X … --orient keep slices it as exported"). All four take
  `--orient keep` to keep the pose the file was exported in (with a warning
  when it rests on a point or an edge), `--face N` to pick a face from the
  ranking, and `--rotate AXIS=DEG` (repeatable) to turn it further. A file auto cannot read is sliced as
  exported, with a warning. platecli turns the model itself and slices with
  OrcaSlicer's own auto-orient off, so the pose shown is the pose printed;
  `--json` reports it as an `orientation` object (`mode`, `face`, `turned`,
  `rotation`, …).
- **`plate orient FILE`** draws the pose and ranks the faces a model can lie
  on (bed contact, overhang, height, whether it stands), and **`plate preview
  FILE`** draws the chosen pose and every ranked face into a PNG. Both take the
  same flags and speak `--json` (`orient.json`, `preview.json`).
- **See and change the orientation in `plate tui`.** After Prepare, the
  results draw the pose that was sliced (from above and from the front)
  before *Start print…*, with a line saying when auto turned the model and
  that `o`, then `0`, keeps the file's orientation. `o` (or *Orient…*) shows
  the model on the plate, drawn in the terminal with the surface that needs
  support tinted, beside its height, bed contact, overhang and ranked faces.
  Keys lay it on a face (`f`/`F`), turn it (`x`/`y`/`z`, Shift to turn
  back), spin it on the plate (`[`/`]`), pick the best face (`a`) or go back
  to the pose it was exported in (`0`). The next Prepare slices it that way,
  and the CLI flags for the pose are shown so it can be repeated with
  `plate slice`. A downloaded model is fetched once, so a new pose re-slices
  without downloading it again. The preview in `plate tui` and `plate go`
  gains an *Orientation* row.
- **A 3MF that holds a model but no G-code is sliced**, by `slice` and `job`
  alike, instead of being refused. Only its object's placement changes when
  it is turned. A pre-sliced 3MF is never re-oriented: asking to is refused
  before anything is uploaded.

### Fixed

- **`plate preflight` no longer passes on an install it cannot slice with.** The
  `profiles-dir` check passed whenever the folder existed, so an OrcaSlicer
  whose profiles `plate` could not read looked ready until `plate slice` failed.
  It now needs the printer profile for the configured `model` and `nozzle`, the
  file `plate slice` loads, and says which one is missing.
- **A command the printer did not acknowledge no longer hangs forever.** On a P1P with
  firmware 01.09.01.00, `plate light on` was applied by the printer but never
  acknowledged. The wait timed out, then closing the MQTT connection blocked for good:
  the command printed nothing and never returned, so a script or an agent waited
  indefinitely on a command that had worked. The client now drops the connection before
  it stops paho's network thread, which is what lets that thread exit. The same fix
  covers `print`, `status`, the live monitor and the TUI's held connection, which closed
  their connections the same way. A command with no acknowledgement now ends in about
  five seconds with the existing "sent, not acknowledged" result.

### Changed

- **On Linux the install hint is the AppImage, not the Flatpak.** The first-run
  text, the "OrcaSlicer is not installed" errors from `preflight` and `slice`,
  the README and the manual now send Linux users to the extracted AppImage, the
  one Linux install slicing is tested with. The Flatpak has never been run with
  `plate`, and OrcaSlicer's Flatpak manifest puts the profiles where
  auto-detection does not look and keeps the sandbox out of the temp folder
  `plate` writes its settings files to. The manual lists it as not supported
  yet.
- **`plate tui` has a new look.** It has its own dark theme, with a light one
  in the command palette (`ctrl+p`). A one-line bar at the top names the
  printer and says its state in words ("Printing", "Paused", "Offline"), not
  firmware names. The dashboard now has three parts:
  - The job, in large type: percent done, time left and the clock time it
    should finish, the layer, and which tray is feeding.
  - The nozzle and bed, each with its recent temperature history.
  - The AMS as tray cards in each filament's own colour.

  One AMS fits an 80x24 terminal with nothing scrolled off. The monitor uses
  the same job panel. Prepare and confirm use compact buttons. A summary
  value now wraps only between its `·` parts, so "Supports: no" stays on one
  line. The help overlay fits one screen in two columns.
- **AMS slots are named the way Bambu Studio and the printer name them: A1–A4,
  then B1–B4.** This applies in the TUI, and in `plate go`'s AMS-changed
  messages and Feed row (`AMS A3 (PETG)`), which said `AMS0·2` before.
  `plate status` and the JSON output are unchanged.
- `bambu_cli.logging_utils.patched_logger` is removed: it imported `unittest.mock` in the shipped package. `set_logger` / `reset_logger` still swap the logger backend. CI now rejects any `unittest`, `pytest` or `mock` import in `bambu_cli/`.

## [0.6.0] - 2026-11-06

### Printer safety

- **A dropped connection no longer resends a command.** When the connection dropped
  after a command reached the printer but before its acknowledgement came
  back, the MQTT client reconnected by itself and resent it: a `gcode` move,
  `stop` or `light` ran twice while the command reported success. Automatic
  reconnect is off; the command is reported as sent but unconfirmed
  (`sent: true`, `acknowledged: false`) and is never resent.
- **An unacknowledged print start is no longer reported as "not printed".**
  When the print command was published but the printer never confirmed it,
  `print` and `job` said `printed: false`, which invites a retry and a second
  print. They now report `printed: null` with `sent: true`, say the printer
  may already be printing, and point at `plate status`. The fields are on the
  `--json` error envelope too (before, it carried only "Command failed").
- **Raw G-code is held to the heater limits.** `plate gcode "M104 S400"` went
  straight to the printer. `M104`/`M109` above 350 °C and `M140`/`M190` above
  150 °C are now refused before anything is sent, as is a temperature that
  is not a plain number (`S4e2`, `S0x190`, non-ASCII digits), including after
  a tool number (`M104 T0 S400`).
- **Pre-sliced files are held to the heater limits too.** A downloaded or
  third-party sliced 3MF (or `.gcode`) went to the printer with whatever
  temperatures it carried. `upload`, `job` and `send` (and `job --dry-run`) now
  read every plate's G-code and refuse a nozzle above 350 °C or a bed above
  150 °C, naming the plate and line. Every line ending (LF, CR, CRLF) and
  every archive entry counts, duplicate names included; G-code or a 3MF that
  cannot be read is refused, and so is a line over 1 MiB.
- **Guided mode re-reads the AMS before it starts a print.** `plate go` and the
  TUI read the loaded filament when the material is chosen; slicing can take
  minutes, and a spool swapped in that time was fed at the temperatures sliced
  for the old one. Start print now reads the AMS again and refuses, with
  nothing sent, if the material or slot changed or cannot be read (upload only
  is unaffected). The summary before confirming gains a Feed row (`AMS0·2
  (PETG)` or External spool) and a Temperatures row with the hottest nozzle
  and bed targets in the file's G-code.
- **Setup asks before using the one printer mDNS found.** Discovery is
  unauthenticated and the access code goes to the configured address, yet a
  lone result was taken without a question. It is now shown and confirmed
  (no falls back to typing the address). An address no printer can have
  (`0.0.0.0`, multicast) is skipped, and one a LAN printer would not have
  (a public address, this computer) is flagged and needs an explicit yes.
- `--ams-mapping` accepts ASCII digits only; `٣` and other Unicode digits that
  `int()` reads were passed through as slot numbers.
- The upload guard that refuses to overwrite the file being printed now waits
  for a full status report, and a print whose report names no file blocks the
  upload too: a partial report without `gcode_file` read as "not printing this
  file" and let the upload through.
- `slice --quality 0.28` (a height with no named profile) now needs a 0.28 mm
  process profile and lists the available heights when there is none; it used
  to slice the Standard profile without saying so. A failed OrcaSlicer run no
  longer replaces an earlier good output file.

- **A1 and A1 mini can be sliced.** Every A1/A1 mini slice failed inside
  OrcaSlicer ("Relative extruder addressing requires resetting the extruder
  position at each layer"): Bambu's A1 profiles omit the per-layer `G92 E0`
  reset and rely on an exemption OrcaSlicer's command line does not apply.
  The machine profile handed to OrcaSlicer now appends `G92 E0` to the
  layer-change G-code when no reset is present (a counter reset with relative
  extrusion; nothing moves). X1/P1 profiles already carry it and are unchanged.
- **P1S, X1 and X1E slice with the Standard profile they asked for.** These
  models have no process profiles of their own and borrow the X1C ones. The
  search took the first file in directory order whose name merely contained
  the model code, which with the real profiles was `0.20mm Bambu Support W @BBL
  X1C` — a profile for printing with support material — for every standard
  slice ("X1" also matched X1C/X1E files, "A1" A1 mini ones). It now requires
  an exact `@BBL <model>` name or a `compatible_printers` entry and prefers the
  requested quality ("Standard", "Fine", ...).
- **No more slicing for a guessed printer.** An unrecognised `model` in
  config.json (including the A1 mini's own product name, "A1 mini") used to
  fall back to the P1P profile — a 256 mm bed — without a warning, as did a
  missing machine profile for the configured model or nozzle. `slice`, `job`
  and `send` now refuse with a config error (exit 1) that names the model and
  the supported list. "A1 mini" and "X1 Carbon" are accepted as spellings of
  `A1M` / `X1C`. The process-profile search no longer borrows another model's
  profile either.
- `setup` no longer turns an unknown model into `P1P`: the interactive prompt
  re-asks (and has no default when discovery found no model), and
  non-interactive setup requires `--model`. `config validate` / `preflight`
  report a new `printer-model` check.
- **Slice overrides can no longer get around the temperature limits.** The
  0-350 °C nozzle / 0-150 °C bed check did not understand OrcaSlicer's own
  comma-list syntax, so `--set-filament nozzle_temperature=400,220` produced
  `M109 S400`; every temperature value is now split and checked, and one that
  is not a plain ASCII decimal is refused (`3_5_0`, `1e2` and non-ASCII digits
  read differently in OrcaSlicer than in the check). G-code and script settings
  (`filament_start_gcode`, `machine_start_gcode`, `post_process`, ...) and
  printer (machine) settings such as `printable_area` — which OrcaSlicer honoured
  when sent through `--set` — are refused outright, and `slice --list-settings`
  no longer lists the G-code ones. Other temperature keys (chamber,
  vitrification, range limits) are bounded too.
- **A printer command is sent once, never repeated.** When the MQTT
  acknowledgement arrived after the timeout, `gcode`, `stop`, `pause`, `resume`
  and `light` published the same command again on each retry (up to three
  times) and then reported `"sent": false` — so `plate gcode "G1 E50"` could
  extrude 150 mm and invite a fourth try. Retries now happen only while nothing
  has been published; a sent-but-unacknowledged command exits 6 with
  `"sent": true, "acknowledged": false` and `next_command: ["status", "--json"]`.
  The TUI's long-lived connection had the same flaw and is fixed too. A PUBACK
  that arrives while the connection is being closed still counts as an
  acknowledgement.
- **Slices now use the filament's and profile's real settings.** Three problems
  stacked up, found together (all measured in real OrcaSlicer G-code):
  `--nozzle-temp` / `--bed-temp` defaulted to 220 / 60 and overwrote every
  filament, so `--filament PETG` or `ABS` printed at PLA temperatures; the
  process and filament profiles handed to OrcaSlicer kept an `inherits`
  reference it cannot resolve from a temp file, so every inherited value fell
  back to a generic default (PETG came out as `filament_type = PLA` at 200 °C,
  acceleration 500 instead of 10000, no elephant-foot compensation); and the
  printer's default plate (Textured PEI) was never applied, so OrcaSlicer
  sliced for the Cool Plate. Both profiles are now flattened like the machine
  profile already was, the temperature flags default to the filament profile,
  and `curr_bed_type` comes from the printer definition (`--set
  curr_bed_type=...` still overrides it). PETG / PLA / ABS now slice at
  255/70, 220/55 and 270/90 °C. Expect different (Bambu-default) speeds and
  print-time estimates than before.

### Fixed

- `download` accepts URLs with non-ASCII paths (pasted from a browser), and
  ASCII STL/OBJ/G-code served as `text/plain` when the URL names a model file.
  Ctrl-C during a download or ZIP extraction removes the partial file. A
  malformed IPv6 host is a clean "Invalid URL" instead of a traceback.
- Printables: a download link that is not a string is reported as an API
  change instead of crashing.
- Config values of the wrong type (a number for `access_code`,
  `cert_fingerprint` or `printer_ip`, a non-object `config.json`) give a
  config error or fall back cleanly instead of a traceback; `camera_port` is
  validated, and `preflight` reports `cert-fingerprint` and `camera-port`
  checks. Timeouts are capped at 24 hours.
- Option abbreviations are off: `--conf` no longer silently means `--confirm`.
- JSON output never contains `NaN` or `Infinity` (invalid JSON): non-finite
  numbers from a printer report become `null`. Over-long AMS numbers no longer
  crash `status`.
- `doctor` no longer leaves an empty temporary file behind when its checks
  stop early; `snapshot --sim` refuses the Docker streamer instead of trying it.
- Slicing: filament profile choice is deterministic (exact name, then
  shortest) and logged; profile directories with `[` or `*` in the path work;
  an absurd temperature override is a validation error, not a traceback.
- Interactive mode: prompts no longer interpret `[...]` as markup, and a failed
  upload or print says so before returning to the menu.
- A failed TLS data-channel setup closes its socket instead of leaking it.

- `status --monitor` exited 0 with no output when the printer refused the
  connection (wrong access code), so a script could not tell it from success.
  It now fails with exit 2 (`failed_step: mqtt`) on a refused connection, on a
  socket/TLS error (previously an "Unexpected error", exit 5), and when the
  printer never answers within the MQTT timeout (previously it waited forever).
- A download blocked by the private-address guard (for example
  `http://localhost/...`) was reported as a retryable network error (exit 2,
  a nested `<urlopen error ...>` message, no hint). It is now a refusal: exit
  5, `failed_step: validate`, a message naming the addresses and suggesting
  `--allow-private-ips`, and `blocked_addresses` in the JSON envelope. The
  branch meant to do this matched on text that only ever reached a log line,
  and its two tests injected that text; they now drive the real error.
- A ZIP with damaged compressed data (intact headers) crashed `job` and
  `download` with "Unexpected error" and a traceback (exit 5), losing the job
  summary. It is now an extract failure: exit 3, `failed_step: extract`.
- Timeouts are validated. `--network-timeout`, `--slicer-timeout`,
  `--command-timeout`, `--upload-timeout` and `--scan-timeout` accepted `-5`,
  `0`, `nan` and `inf` (with `nan`/`inf` a slice could never time out); they now
  require a positive, finite number of seconds (exit 5 otherwise). A bad
  `*_timeout` value in config.json is ignored with a warning instead of
  crashing before the command runs, and `config validate` reports it under a
  new `timeouts` check.
- The print command always named `Metadata/plate_1.gcode`, so a pre-sliced
  3MF whose only sliced plate was another one failed on the printer, and a
  3MF with no sliced plate at all was uploaded and sent to print. `job`/`send`
  now read which plates are sliced: plate 1, or the only sliced plate, is
  printed (with a warning when there are several); an unsliced 3MF is refused
  before upload. `print`, `job` and `send` take `--plate N`, and the JSON
  reports `plate`. Time estimates for a multi-plate 3MF are for the printed
  plate, not the last one.
- Slicing no longer litters the output folder. OrcaSlicer also writes
  `plate_1.gcode` and `result.json` into its output directory, which was the
  user's folder — by default the model's own — so every slice left both
  behind and overwrote same-named files. OrcaSlicer now writes into a private
  temporary directory and only the sliced 3MF is moved out.
- `setup --migrate-access-code` with both `access_code` and `access_code_file`
  deleted the inline code without looking at the file. When the file did not
  exist, or held a placeholder, that left no usable access code. A missing file
  now receives the inline code; an unreadable or placeholder file keeps the
  inline code and reports an error.
- `snapshot --json` via the Docker streamer reported `"docker_container":
  "bambu_camera"` whatever `camera_container_name` was set to; it now reports
  the container actually used.
- `upload` (and `job`/`send`, which upload through it) refuses to replace the
  file the printer is printing right now: an upload deletes the old file on
  the printer first, and re-running a job on the same model mid-print would
  pull the file out from under the running print. What the firmware does in
  that case has not been verified on hardware; this check is the code-level
  safeguard. It asks the printer for its current job first (exit 4 if that is
  the same file); if the printer cannot be asked, the upload goes ahead.
- Printing a plain `.gcode` file is now flagged as unverified: `print` sends
  every file with `project_file`, which names a plate inside a 3MF, and it has
  not been confirmed that Bambu firmware starts a plain `.gcode` that way (or
  through the documented `gcode_file` command, which a community report says
  does not start custom files). `print` warns before sending one; the open
  question is listed in docs/live-printer-smoke.md.
- `plate setup --<value>` now updates that value in an existing config, as the
  manual and troubleshooting guide already described (`--printer-ip` after a
  DHCP change, `--access-code-env` after rotating the LAN code,
  `--profiles-dir`/`--orca-slicer`, `--cert-fingerprint` to re-pin). Before,
  a partial non-interactive setup failed on "missing required values", and the
  path and pin flags alone started the interactive wizard and ignored the
  flag. Values not passed are kept; the access code, pin, address and model
  only when `--serial` is unchanged.

### Security

- **`insecure_tls` no longer switches off a configured certificate pin.**
  With both `cert_fingerprint` and `insecure_tls` set, MQTT and the camera
  skipped the pin and accepted any certificate. A pin is now always checked.
- **Untrusted names cannot drive the terminal.** File names from the printer's
  FTP listing, MQTT report fields (`gcode_file`, AMS tray types, error text)
  in `status`, `status --monitor` and the TUI, mDNS names and prompt text could carry ESC sequences (clear the screen,
  write the clipboard with OSC 52) or bidi overrides that make one name read
  as another. They are shown with control and bidi characters replaced, and
  names with them are refused for upload (download renaming replaces them).
- A hostile or corrupt MQTT report (deeply nested JSON, an over-long integer,
  non-object JSON, `1e999`) is ignored instead of killing the client's network
  thread, which left a held session reporting stale state, or stopping
  `status --monitor` from ever seeing the end of the print.
- A URL password holding `/`, `?` or `#` (`user:pa/ss@host`, `user:12/ss@host`)
  is now redacted and the URL refused: the parser read it as a host and port,
  so the password was echoed in errors and JSON, and with a digit prefix the
  request went to host `user` with the password in its path. `https:///user:pw@host`
  and similar host-less forms are redacted too.

- **`"camera_allow_streamer": "false"` no longer enables the unpinned camera
  streamer.** The key was read with `bool()`, so any non-empty string —
  including `"false"` — turned on the Docker streamer that ignores
  `cert_fingerprint`. Camera switches now use the same strict reader as
  `insecure_tls`: JSON booleans, 0/1 and true/false spellings are honoured, and an
  unreadable value falls to the safe side (streamer off, `camera_direct_only`
  on) with a warning.
- **SSRF filter hardening**: `netsafety` now unwraps IPv4-mapped IPv6,
  deprecated IPv4-compatible IPv6 (`::/96`), 6to4, and NAT64 (`64:ff9b::/96`)
  addresses and checks the embedded IPv4, and explicitly rejects IPv4/IPv6
  multicast (`224.0.0.0/4`, `ff00::/8`) and deprecated site-local IPv6
  (`fec0::/10`), which Python stdlib `ipaddress` treats as global. Public hosts
  reached through NAT64 on IPv6-only networks stay reachable.
- **FTP remote-path validation (defense in depth)**: `BambuPrinter` now rejects
  remote paths containing CR, LF, or NUL before any `STOR`, `RETR`, `DELE`, or
  `NLST`, returning a clean failure. `ftplib` already refuses CR/LF on the
  control channel; this adds the NUL check and avoids an unhandled `ValueError`.
- **URL validation & DoS prevention**: download URL validators now reject
  whitespace and ASCII control characters up front, and `downloader` catches
  low-level `http.client.HTTPException` to prevent unhandled tracebacks.
- **Filename sanitization**: remote and local download filename sanitizers now
  strip and reject ASCII DEL (`\x7f`).

### Changed

- README: the "Print something" first-run steps (which start with installing
  OrcaSlicer) now come before the "Try it in 30 seconds" simulation section,
  and that section says plainly that `plate --sim status` needs neither a
  printer nor OrcaSlicer while a real print needs both. No CLI behaviour
  changed; the empty-`HOME` first-run contract is now pinned by tests:
  `plate preflight` reports the missing config, OrcaSlicer binary, and BBL
  profiles as three separate checks, `plate setup --sim` without a TTY prints
  the non-interactive `--printer-ip`/`--serial`/`--access-code-file` hint
  instead of a traceback, and `plate --sim status` still exits `0`.

## [0.5.1] - 2026-08-28

### Fixed

- **First-run honesty for people, not agents.** Bare `plate` outside a terminal
  (a pipe, CI, `plate | less`) now prints a short four-step first-run guide —
  install OrcaSlicer (a second slicer, not Bambu Studio), turn on LAN mode and
  read the IP / serial / LAN access code off the touchscreen (not the account
  password; it rotates), `plate setup`, `plate go` — instead of the full
  argparse dump. It still exits `5`, keeps stdout empty, and never launches the
  wizard or the TUI. The README and user guide lead with that same path;
  `plate job <url> --confirm` moves to the scripts-and-agents section.
- `--confirm` copy now says what happens without it, per command: `job` /
  `send` still download, slice, and **upload** (exit `0`,
  `"uploaded_not_printed"`); only `print` / `stop` / `pause` / `resume` /
  `gcode` / `delete` refuse. `plate go` help no longer claims "no slicer" — it
  still runs OrcaSlicer, you just never learn its flags. `--sim` help says it
  is a fake printer (no hardware, no config, not a protocol test). The `go` /
  `tui` non-TTY refusal points scripts at `plate job <url> --json` and says
  that `--confirm` is what starts a print.
- Expected failures were logged twice — once by the failing step and again by
  the CLI's error handler. They now print once. The missing-OrcaSlicer error no
  longer adds a contradictory "update config.json / tools/" hint when nothing
  is installed, and the "HTML page did not contain a direct model file link"
  error names what to use instead (a direct `.stl` / `.3mf` URL, a Printables
  model page, or a local file) — previously that hint was unreachable code.
  `plate doctor` with no printer configured now points at `plate preflight`
  and `plate --sim status`.

## [0.5.0] - 2026-08-26

### Added

- **`plate tui` — a full-screen terminal UI** (optional extra:
  `pip install 'platecli[tui]'`). A live dashboard (printer state, temperatures,
  progress, AMS trays), a guided prepare screen (source validation, material and
  quality presets with the AMS-loaded filament pre-selected, supports, slice +
  time/filament preview), an explicit print-confirmation dialog (start / upload
  only / cancel), and a live job monitor that follows a print to its terminal
  state. It is a front-end over the existing pipeline — source validation, AMS
  detection, download/slice, and the `job` request are the very same shared code
  `plate go` runs, so the two cannot drift. Safety is unchanged: a print starts
  only from the confirm dialog, upload-only leaves the file unstarted,
  cancelling preserves the sliced file and says where it is, leaving the monitor
  never stops a print, and quitting is refused while an upload is in flight.
  `plate go` is unaffected and remains the no-extra-dependency path for SSH,
  dumb terminals, and screen readers. Like `go`, `tui` is interactive-only:
  `--json` and a non-TTY stdin exit `5` with the standard error envelope.
  The prepare screen also offers **advanced slice settings** (`s`): a grouped
  form over the named `slice` flags, plus an *Add an override* editor (a key, a
  process/filament bucket, and a value) for everything the named flags do not
  cover, recorded as `--set` / `--set-filament`. Blank fields keep profile
  defaults, unsafe values are refused by the same validation the CLI applies,
  and touching nothing leaves the slice byte identical to before. Use
  `plate slice --list-settings` to see which keys your profiles accept.
### Removed

- Python 3.9 support. The floor is 3.10 so every install resolves patched
  `zeroconf` (no 3.9-only advisory residual).
### Changed

- 3MF estimate parsing walks the zip namelist in one pass and stops reading a
  gcode header once both time and filament weight are known.

- `upload` / `job` `--json` include `size_verified` (`false` when the printer
  omitted FTPS `SIZE` after the transfer). Mismatch is still a failure.

- Command handlers raise `BambuError` instead of emitting a JSON error and
  then aborting. `cli.main` is the sole error-envelope writer
  (`write_error_envelope`). Soft statuses (`confirmation_required`, etc.)
  still emit their own contracts.

- Tests import the real `paho-mqtt` package instead of stubbing it in
  `sys.modules`. Audit-named test files are renamed to topic names.

- The `[tui]` extra now requires Textual 8.x (`textual>=8.0,<9.0`). The
  previous `<2.0` cap was hiding an 8.x `Select` API change (`Select.NULL`
  replaced `Select.BLANK`/`False` for no selection). Pilot tests read
  `Static.content` instead of the removed `renderable`.

- The TUI dashboard and monitor keep one MQTT TLS session for the process
  instead of opening a new connection on every refresh. One-shot CLI commands
  still connect and tear down.

- `--json` emitters construct `bambu_cli.contracts` objects. `status --json`
  no longer flattens firmware fields onto the envelope; they stay under
  `printer`. Errors go through `ErrorEnvelope`; `job` success/failure through
  `JobOk` / `JobError`.

- MQTT client construction, command/status, print-ack, and the monitor loop
  live in separate `protocols/mqtt_*.py` modules. TLS pinning uses a real
  `SSLContext` subclass (`PinningSSLContext`) instead of patching
  `wrap_socket` on a stock context.

- **`plate snapshot` no longer falls back to the Docker streamer by default.**
  The streamer does not honour `cert_fingerprint`, so a failed direct grab now
  aborts unless you set `camera_allow_streamer` in config or pass
  `--allow-camera-streamer`. X1-series printers need that opt-in.
  `camera_direct_only` still forbids the streamer even when the opt-in is set.
  The snapshot command moved out of `protocols/camera.py` into
  `bambu_cli.commands.snapshot`.

- **`plate tui` prepare screen is now two columns.** The form (source, material,
  quality, supports, the Prepare/Settings buttons) sits on the left and what the
  run produced — status, the time/filament estimate, and *Start print…* — on the
  right, so the estimate you waited for is visible next to the form instead of a
  scroll below it. The source box is one row with its label beside it, matching
  the settings screen. Below 100 columns the two halves would be too narrow for
  a material label, so the screen keeps the single-column layout there; on a
  narrow terminal a finished prepare — or a failed one — now scrolls itself into
  view instead of landing off-screen. The results side is a titled *Result* box
  that says what pressing *Prepare* will put in it, rather than an empty half
  screen with a disabled button floating in it, and the form's material,
  quality, supports and button groups are one width, so the column has a
  straight right edge instead of four different ones. Nothing about what the
  screen does changed.
- **`plate tui` no longer breaks up a long value in the print summary.** Model,
  printer, material and estimate are laid out as a real two-column grid on both
  the prepare screen and the confirmation dialog, so a value that wraps —
  "Bambu Lab P1S, 0.4mm nozzle" on a narrow column — continues under the value
  instead of restarting in the label column, where "nozzle" read like a field
  name of its own. A long file name is now wrapped in full rather than cut short
  with an ellipsis, and square brackets in a file name still render verbatim.
- **`plate tui` advanced settings are clearer to fill in.** The screen previously
  asked you to hand-edit a `KEY=VALUE` string, with a `filament:` prefix to
  remember and no help on what a setting expects. Now the named flags with a
  fixed option set (wall type, support type, seam position, ironing) are
  dropdowns, and anything else is added as a name, a *process*/*filament* bucket
  and a value — the same split `--set` and `--set-filament` make. Pending
  overrides are a list you can click to edit or remove one at a time. The bucket
  resets to `process` for each new key instead of carrying the previous choice
  over, so a process setting can never be sent as a filament override by
  accident. An empty value is still allowed, since clearing a setting is a
  legitimate override.
  The screen was also rebuilt visually: each field is one row (label beside its
  control) instead of a stacked label over a bordered box, so a 80x24 terminal
  shows three whole groups rather than four fields; every field carries an
  example value; and the header names the screen you are on.
- Internal refactor only — no user-visible change. Extracted the path,
  JSON-mode/redaction, and argparse-coercion helpers out of `bambu_cli/cli.py`
  into three focused modules (`bambu_cli/paths.py`, `bambu_cli/jsonio.py`,
  `bambu_cli/argutils.py`), so domain modules no longer import private
  `_underscore` helpers from the CLI entrypoint (roadmap B.4). Behaviour,
  output, JSON envelopes, and exit codes are unchanged; `cli.py` re-imports the
  same helpers from their new homes.
### Fixed

- Windows `--json`: local path fields (`file`, `path`, `output`, `local_path`,
  `workdir`, `config_path`, the `job` step paths, …) are emitted with `/`
  separators instead of `\`. A single envelope previously mixed `\` in its
  typed path fields with the `/` used by human-facing messages, remote printer
  paths, and archive entries, so a consumer could not compare or join two path
  fields without knowing which produced which. `~` home compaction is
  unchanged. No effect on macOS/Linux.

- User-facing docs now match shipped behaviour for `--confirm` on `job` /
  `send` (upload still runs; exit `0` `uploaded_not_printed`), the fail-closed
  camera streamer (opt-in, not auto-fallback), `doctor` fingerprint/`-v`
  output, STEP/STP slice precedence, and sdist-relative links to repo-only
  quality docs.

- MQTT print-path integrity: `plate print` no longer reports a false
  `Print started` (exit 0) when the printer connection is refused. A refused
  CONNACK (e.g. wrong/rotated LAN access code) is delivered asynchronously via
  `on_connect`; it is now tracked and surfaced as a network error with
  `printed: false`, matching the status path.
- MQTT print/command payloads are now published exactly once per attempt. paho's
  auto-reconnect could re-fire `on_connect` inside the acknowledgement window and
  silently re-issue a state-changing command (print-start, pause, stop, gcode) to
  a printer that may already be executing the first. A once-flag prevents any
  reconnect from re-publishing.
- `plate print` now honours the printer's `project_file` acknowledgement: an ack
  carrying `result: fail` (e.g. invalid `ams_mapping`) is reported as a printer
  error instead of success.
- `plate print` no longer misattributes a stale, latched `print_error` from a
  previous job (arriving on the first periodic status report) to the new print.
  Errors are only blamed on this command once its own `project_file` ack has been
  seen.
- `plate pause/stop`/gcode commands now publish at QoS 1, so success reflects a
  broker acknowledgement rather than a bare local socket write.
- `plate config show`, `plate setup --migrate-access-code`, and `plate doctor`'s
  interactive cert-fingerprint pin now read config.json tolerant of a UTF-8 BOM
  (utf-8-sig), matching `load_config`. Previously these commands opened the file
  as plain utf-8 and failed on a BOM'd config (PowerShell `Set-Content -Encoding
  utf8`, Notepad "Save as UTF-8") that every other command loads fine — the
  diagnostic tools contradicted the working commands, and the doctor pin silently
  declined a security control the user had opted into. All config reads now route
  through one shared `config.read_config_json`.
- A failure to tighten config.json to 0600 (EPERM on exFAT/vfat/NTFS mounts,
  network shares, or a root-owned-but-readable file) no longer aborts every
  command. The chmod is now best-effort: it warns and still reads the (readable)
  config, instead of hard-failing and having `preflight` misreport the file as
  invalid JSON.
- Access-code migration is now idempotent/retryable across its two writes. If the
  config write fails after the secret file was written, the just-created orphan
  secret file is cleaned up; a retry that finds an identical pre-existing secret
  file (its own resumed output) now completes instead of wedging behind "target
  already exists".
- The interactive setup wizard now rejects an empty or placeholder access code
  (re-prompting) instead of writing an immediately-broken config and, on a re-run,
  replacing a working credential with the empty one.
- `plate --json <bad global flag>` now always emits the JSON error envelope and
  exits `EXIT_COMMAND_ERROR` (5). An invalid value for a typed global flag (e.g.
  `plate --json --network-timeout abc status`) previously bypassed the envelope
  and exited `2` — which this CLI's contract maps to `EXIT_NETWORK_ERROR` — so
  an agent saw a silent, misclassified failure with no structured error object.
- Ctrl-C / EOF during a `--json` run now emits an `interrupted` JSON error
  envelope on stdout (and sends the human "Operation cancelled by user." line to
  stderr) instead of printing plain text to stdout, keeping the machine channel
  parseable like every other failure path.
- `plate upload … --dry-run` now surfaces the real failure reason (a TLS
  cert-pin mismatch, a bad access code, an unreachable printer) instead of the
  fixed, misleading "Could not reach printer." — a security-relevant pin failure
  is no longer indistinguishable from the printer being off.
- `plate snapshot` on A1/A1M no longer swallows configuration errors: a domain
  abort raised while acquiring the printer (e.g. a malformed `access_code`) now
  propagates with its own exit code instead of being demoted to a debug log and
  falling through to the Docker path. A file-write failure on the direct-grab
  path (disk full, permission denied) now exits `EXIT_FILE_ERROR` with a JSON
  error object rather than escaping as an uncaught traceback.
- `plate doctor` (and the written `printer_capabilities.json`) now reports
  `camera_snapshot: true` for A1/A1M, matching the model-agnostic direct camera
  grab those printers actually support; previously it reported `false` and an
  agent would skip a working snapshot feature.
- Guided wizard (`plate go`): AMS material detection no longer names the wrong
  filament. It now trusts only the tray the printer marks active, scanning all
  AMS units (a non-active spool in an earlier unit no longer shadows the active
  tray in a later one), and treats the `tray_now` external-spool sentinel
  (254/255) as "nothing loaded from the AMS."
- Guided wizard: the confirmed print now feeds from the AMS (`use_ams=true`)
  when the wizard detected an AMS-loaded filament and the user kept that
  detected material; otherwise it keeps the conservative external-spool default.
  Previously every guided print sent `use_ams=false`, stalling AMS-only machines.
- Guided wizard: extracting a local `.zip` no longer crashes with an uncaught
  traceback on password-protected or Deflate64 archives; those now surface a
  clean extract-step error (the fix in `_extract_zip_model` also covers the
  `plate job` pipeline).
- `_display_path` no longer mangles sibling paths in JSON output: a path under a
  directory whose name merely starts with `$HOME` (e.g. `/home/user2/...` when
  `$HOME` is `/home/user`) is left intact instead of being rewritten to a
  non-existent `~2/...`. It now requires a separator boundary after the prefix.
- `_resolve_ip` no longer permanently caches DNS failures: a transient resolve
  failure or a join-timeout is returned without caching, so later calls retry
  (only genuine successes are cached). The resolver thread is a daemon.
- `redact_url_credentials` now strips userinfo from scheme-relative URLs
  (`//user:pass@host/…`), closing a gap where such a URL echoed into a log line
  or JSON error detail reached output with its password intact.
- **Test-suite integrity (deep audit):** tautological assertions in
  `test_mqtt_print_and_setup.py` replaced with discriminating checks
  (`list_files()` must return a `list`, `delete_file()` must return `True`
  (fire-and-forget FTPS semantics), `status()` must return a `dict`, `_validate_slice_options(valid)`
  must return `None`, `_process_profile_compatible` asserts exact `True`/`False`);
  `_SIM_FTP_FILES` dict now snapshot-restored around every test via autouse conftest
  fixture; `test_coverage_platform_paths.py` permission test now asserts
  `status == "warning"` and the `chmod 600` hint for a 0o644 file; contract suite
  slice fixture replaced with real hermetic emitter output via orca stub.
  `tests/agent_cli_smoke.py` no longer sets `BAMBU_KEEP_WORKDIR=1` at import time
  (it now only lives in the subprocess env), so importing it can no longer suppress
  workdir cleanup across the whole pytest process; the defensive `delenv` guards in
  `test_job.py` were removed. `tests/live_printer_smoke.py` now resolves `BAMBU_CLI`
  lazily on first use instead of at import, so a set-but-invalid `BAMBU_CLI` (e.g.
  containing `--sim`) can no longer break collection of the hermetic suite.
- **Docs honesty:** `AGENTS.md` architecture-debt section updated to reflect that
  B.4/B.5 both landed; SECURITY.md and README corrected to clarify that `job`/`send`
  without `--confirm` exits `0` with `uploaded_not_printed` (not exit 5); `docs/api.md`
  `stop` section now references `schemas/stop.json` (published since 0.4.0);
  `docs/quality-roadmap.md` schema-gaps and B.4/B.5 stale claims corrected;
  `docs/test-backlog.md` schema count updated 19 → 25; `docs/manual.md` Windows
  detection table corrected to list both `orca-slicer.exe` (current) and
  `OrcaSlicer.exe` (older) per directory; `AGENTS.md` sdist table now includes
  `docs/manual.md` and `docs/troubleshooting.md`.

- `plate job/send <url> --dry-run` now reports `would_slice` consistently with
  the real run. The dry-run predictor previously returned `would_slice: false`
  for sources whose extension it could not read from the URL path (Printables
  model pages, extension-less direct links), even though the real run downloads
  a model file (falling back to `.stl`) and slices it. The prediction and the
  real run now share one slicing predicate, so a dry-run pre-check no longer
  disagrees with what actually happens.

- `plate download`: fixed a crash when a `Content-Disposition: attachment;
  filename="*.zip"` header upgraded a resolved-name download to an archive. The
  archive temp file was never created on that path, so the transfer body did
  `open(None, "wb")` and reported a spurious network error; archive downloads now
  always get a temp path.
- `plate download`: 0-byte placeholder files with the requested name (reserved by
  the collision-avoidance step) are no longer left on disk when a download fails,
  is re-targeted by a redirect/`Content-Disposition`, upgrades to an archive, or
  re-resolves an HTML page. Previously an agent/user could slice or upload the
  empty placeholder believing the download succeeded.
- `plate download`: a Printables GraphQL error-shaped response (`{"errors": [...],
  "data": null}`) now degrades to a clean resolve error instead of an unhandled
  `AttributeError`/`TypeError` traceback. Null `stls`/`gcodes` fields and file
  entries missing `id`/`name` are also handled gracefully.
- `plate download`: a password-protected/encrypted ZIP member now reports an
  extract failure (`EXIT_FILE_ERROR`) instead of a misleading network error — the
  `RuntimeError` `zipfile` raises for encrypted members is mapped to the extract
  path. The extraction placeholder is also cleaned up on member-write failures.
- `plate slice`: a stale pre-existing `*_sliced.3mf` is no longer accepted as
  fresh output. `slice` now snapshots the output path before running OrcaSlicer
  and rejects a file the run did not rewrite, so a failed re-slice can no longer
  report success (and be uploaded/printed) with an outdated model.
- `plate slice`: on a slice timeout or Ctrl-C the whole OrcaSlicer process group
  is now killed (`start_new_session` + `os.killpg` on POSIX), so `xvfb-run`'s
  Xvfb and OrcaSlicer children are reaped instead of surviving as orphans burning
  CPU. Windows behaviour (plain `kill()`, no wrapper) is unchanged.
- `plate slice`: an unrecognized `--quality` value (e.g. a typo like `High`, or an
  unsupported layer height) now logs a loud warning before falling back to
  `0.20mm Standard`, instead of silently slicing at a different layer height.
- `plate job/send`: `--copies` on a printer-ready source (`.3mf`/`.gcode`) now
  warns that copies only apply when slicing (and flags `copies_ignored` in the
  JSON/dry-run summary) instead of silently printing a single copy.
- `plate job/send`: an unreadable/IO-erroring ZIP archive (e.g. `PermissionError`,
  disk-full during member extraction) now emits the structured job-failure summary
  (`failed_step: "extract"`) instead of escaping as an unstructured error.
- `plate job/send <model> --dry-run`: a 0-byte/unreadable sliceable model now fails
  the dry-run, matching the existing printer-ready empty-file check (dry-run parity).
### Documentation

- Troubleshooting gained the three `plate tui` symptoms, keyed to the exact strings
  the command prints: the missing `[tui]` extra (exit `1`), the interactive-only
  refusal in a script, pipe, or `--json` run (exit `5`), and an override that is
  accepted but changes nothing — the *Applies to* bucket, which is what stops a
  filament key being sent as a silently-ignored process override.
- SECURITY.md now states how deliberate-intent works in the interactive front-ends.
  The threat model described `--confirm` as the gate for physical actions, which is
  true of the non-interactive commands but not of `plate go` / `plate tui`, where the
  user never types the flag and the equivalent gate is an explicit confirmation
  dialog. Both remain unscriptable (`--json` and non-TTY stdin exit `5`).
- AGENTS.md: the module table now lists `interactive/`, `tui/`, `tlspin.py`,
  `netsafety.py`, `printables.py`, `ams.py` and `utils.py`; `go` and `tui` are marked
  explicitly as human-only surfaces with no machine contract; and a stray paragraph
  that had been splitting the quality-gates table in two (breaking its rendering on
  GitHub and PyPI) was moved below it.
- CONTRIBUTING.md lists all eight CI smokes instead of four, and explains why
  `python_compat_smoke.py` is worth running by hand: PEP 604 `X | None` passes ruff,
  mypy, and the local suite while breaking Python 3.9 at import time.
- Measured coverage/test numbers refreshed across the quality roadmap and test
  backlog from the current matrix (Linux 88.4%, Windows 88.09%, macOS 88.33%),
  replacing figures dating from before the TUI work.
### Security

- `read_3mf_estimate` now refuses `Metadata/slice_info.config` members larger
  than 10 MB and falls back to the gcode header, so a zip-bomb / oversized XML
  in a downloaded `.3mf` cannot exhaust memory.

- `insecure_tls` is now coerced strictly and fails **closed**. A hand-edited
  JSON string such as `"insecure_tls": "false"` (or `"no"`/`"0"`) is a truthy
  Python string and previously silently DISABLED TLS certificate validation for
  MQTT/FTPS/camera while the user believed it was off (fail-open). Only a JSON
  boolean `true` (or the explicit string spellings `"true"`/`"1"`/`"yes"`/`"on"`)
  now enables it; any other value keeps validation ON and warns. `preflight` /
  `config validate` also flag a non-boolean `insecure_tls`.
- Migrating an inline `access_code` out of config.json no longer leaves a
  plaintext copy of the credential behind in `config.json.bak`. The backup that
  `_secure_write_json` normally keeps for crash recovery is suppressed (and any
  stale `.bak` scrubbed) whenever the previous config held an inline secret being
  removed — for both `plate setup --migrate-access-code` and the wizard's
  inline→file switch. Without this the migration was defeated: the secret it
  removed from config.json persisted in the sibling `.bak`.
- A config carrying BOTH an inline `access_code` and an `access_code_file` now
  uses the **file** (matching the migration story) and warns loudly about the
  conflict, instead of silently authenticating with the possibly-stale inline
  value. `setup --migrate-access-code` now strips the stale inline key in that
  state instead of no-op'ing, and `preflight` flags the lingering inline key.
- `plate setup` with both `--access-code` and `--access-code-file` no longer
  silently overwrites an existing secret file (secret-file writes are backup=off,
  so the old credential — possibly shared with another printer profile — was
  unrecoverable). It now refuses unless `--force` is passed.
- `plate slice`: the bed-temperature safety bound (`MAX_BED_TEMP_C`) is now applied
  to any `*_plate_temp` / `*_plate_temp_initial_layer` override, not just the four
  legacy plate types. OrcaSlicer 2.2+ `supertack_plate_temp` (Cool Plate SuperTack)
  overrides previously bypassed the range check.
- `plate job/send --dry-run`: the output-directory writability check now uses a real
  create-and-remove probe instead of `os.access(W_OK)`, which ignores NTFS ACLs on
  Windows — a dry-run against an ACL-denied location no longer falsely reports
  success where the real run would fail.
- Consolidated TLS certificate-fingerprint pin verification into a single shared
  `bambu_cli.tlspin.verify_cert_fingerprint`, used by MQTT, FTPS (control and data
  channels), and the direct camera grab. Previously each transport carried its own
  hand-written copy of the security-critical compare. The shared verifier fails
  closed on a missing pin, a mismatched pin, or an unobtainable peer certificate,
  and uses a constant-time comparison (`hmac.compare_digest`) on normalized hex.
  The pin is validated to be exactly 64 hex characters before comparison, so a
  malformed or non-ASCII pin (e.g. a copy-pasted homoglyph or non-breaking space)
  fails closed with the caller's error type rather than raising a `TypeError` that
  could escape into a transport's generic fallback. Behaviour is otherwise
  equivalent at each call site, with one further hardening: the camera path now
  fails closed on a missing peer certificate instead of raising an unhandled
  `AttributeError` that previously fell through to the unpinned Docker streamer.

## [0.4.0] - 2026-07-29

### Added

- Foundations for interactive guided-print mode (`plate go`).
  This is internal groundwork only — no new subcommand, no prompts, and no change
  to any existing command's behavior. The wizard itself follows in a later release.
  - `bambu_cli/slicer/estimate.py` reads print time and filament weight from an
    OrcaSlicer-produced `.3mf`, so a future preview can show an estimate before
    anything is sent to the printer. It prefers `Metadata/slice_info.config` and
    falls back to the header of `Metadata/plate_N.gcode`. It never raises —
    callers get `Estimate(None, None)` on any failure — and time and weight
    degrade independently, so a half-readable file still yields the half it has.
    Implausible values (non-positive, over 30 days, over 10 kg) are treated as
    unparsed on the principle that a wrong estimate is worse than a missing one.
  - `bambu_cli/interactive/presets.py` maps friendly material and quality choices
    onto the flags `job` already accepts, so the wizard can expose zero slicer
    knobs. Material presets carry their own nozzle and bed temperatures, sourced
    from the Bambu `@base` filament profiles.
- Interactive guided-print wizard `plate go`. It walks you from a model URL (or
  local file) to a running print without touching a slicer: paste a source, confirm
  the printer, pick a material and quality preset, answer one supports question, see
  a time/filament preview, then a default-No confirm before anything is sent. It is a
  front-end over the existing pipeline — it drives the same `download` → `slice` →
  `job` machinery `plate job` uses, so slicing is bit-identical. Notes:
  - Interactive by design: `go` requires a TTY on stdin. Piped/non-interactive stdin
    is refused with a pointer to `plate job <url> --confirm` for scripts, and `--json`
    always emits the error envelope (schema `docs/schemas/go.json`) and exits 5 —
    interactive mode has no machine contract. `go` is a local command, so an
    unconfigured printer reaches the wizard, which offers to run `plate setup` itself
    rather than hard-failing at the network gate.
  - The confirm step defaults to No; answering Yes is the deliberate-action gate,
    equivalent to `job --confirm`. Declining offers an upload-only path, and declining
    that keeps the sliced file rather than deleting it.
  - New package `bambu_cli/interactive/` (`prompts.py`, the only module that touches
    interactive input, and `session.py`, the linear state machine). Both the prompt
    layer and the pipeline collaborators are injectable, so the whole flow is tested
    without a TTY, a printer, a network, or a real slicer.
  - Bare `plate` (no subcommand) now launches the wizard when stdin **and** stdout
    are both TTYs and `--json` was not passed. Every non-interactive context — CI,
    pipes, `subprocess`, `plate | less`, `--json` — keeps the previous behavior
    (help to stderr, exit `5`), so no script or agent can observe a change. The
    top-level `--help` epilog now advertises `plate go`.
  - The material step is AMS-aware: it reads the loaded filament from printer status
    and, when it matches a preset (PLA/PETG/ABS/TPU), offers it as the prompt default
    marked "(detected in AMS)". The read is best-effort through the existing status
    machinery — any MQTT error, timeout, missing AMS, or unknown material falls back
    silently to the plain PLA default and never blocks the wizard.
- `camera_direct_only` config key (default `false`): when set, disables the Docker/RTSP streamer fallback so any direct port-6000 grab failure aborts instead of silently falling through to the unauthenticated streamer. Closes the remaining camera fallback residuals noted in SECURITY.md. X1-series printers still need the streamer; unset `camera_direct_only` for them.
- Published JSON schemas for the last four `--json` commands that lacked them:
  `upload.json`, `files.json`, `stop.json`, `setup.json`. README has claimed
  "every command speaks `--json` with published schemas" for a while; that is now
  true, and enforced rather than asserted.

### Changed

- `main` now carries a `.devN` version between releases (`0.4.0.dev0`). It kept the
  released version after 0.3.0, so `plate --version` from a source checkout printed
  `0.3.0` while running seven commits of unreleased code — and the bug-report
  template asks users to paste exactly that string. `docs/releasing.md` gains a
  post-release step so this cannot recur, and step 1 now says explicitly to drop the
  suffix when releasing, since `release.yml` compares the tag to `pyproject.toml`
  exactly.
- Schema coverage is derived instead of hand-maintained. The contract suite reads
  the subcommand list from `build_parser()` and fails if a command has no schema,
  if a schema's `$id` disagrees with its filename, if a schema file is
  unreferenced, or if the `docs/api.md` table omits one. The previous
  hand-written list had already drifted — it omitted `status.json`.
- `status_event.json` and `version.json` gained the `$id` and `title` fields the
  other schemas already carried, so every published schema is self-identifying.
- CI coverage floor raised **81 → 83**. Measured coverage had reached 84.10% on
  Linux while the gate still accepted 81, leaving three points of silent
  regression room; the existing drift guards pin the test count and the floor but
  never the measured percentage. 83 rather than 84 because **Windows is the
  binding leg at 83.85%** (Linux 84.10%, macOS 84.08%, Linux 3.9/3.12 ~84.3%), so
  a floor of 84 would fail CI on Windows.

### Fixed

- Material presets for the upcoming `plate go` wizard name their filament profile
  in full (`Bambu ABS @base`) rather than by bare material (`ABS`). `slice` matches
  `--filament` as a case-insensitive substring against every `@base` profile and
  takes the first `os.listdir` hit, so a bare `ABS` also matches
  `Bambu Support for ABS @base.json` — support-interface filament — and `TPU`
  matches `Generic TPU for AMS`. Because `os.listdir` order is filesystem-dependent,
  the profile chosen could differ between Linux and Windows. Caught before the
  wizard shipped; a regression test pins each preset to exactly one profile. The
  underlying substring matching in `slice`/`job` is unchanged and still matches
  loosely by design — only the preset values are now unambiguous.

- `tests/privacy_smoke.py` no longer treats the tokens of a GitHub noreply email
  as local account names. It split `user.email` on every non-alphanumeric
  character, so a `<id>+<login>@users.noreply.github.com` address produced
  `users`/`noreply`/`github` patterns that flagged every tracked file containing
  the word "users" — destroying the "any tracked-file hit is a real leak" triage
  rule. Email candidates are now mined only from the local part (before `@`),
  numeric id prefixes are dropped, and `users`/`noreply`/`github` are in
  `GENERIC_LOCAL_NAMES` as a backstop. Covered by a new hermetic regression test
  (`tests/test_privacy_smoke_patterns.py`).
- Auto-repair of URL-derived filenames is now correct in four ways it was not, and
  the repairer is guaranteed to produce names the printer-side check accepts.
  Previously `_sanitize_download_filename` could emit a name `_safe_remote_name`
  refused, meaning a model could download and then fail to upload.
  - **Windows device names are detected before the first dot.** The check used
    `os.path.splitext`, which strips only the last extension, so `aux.gcode.3mf`,
    `con.gcode.3mf` and friends passed both functions — and `.gcode.3mf` is the
    print-ready format this tool produces. On Windows those names are unusable.
  - **The length cap is enforced in UTF-8 bytes, not characters.** 160 CJK
    characters is 480 bytes and exceeded ext4's 255-byte limit, so the repairer
    produced names the local filesystem rejected with `ENAMETOOLONG`. Truncation
    stops on a codepoint boundary, so no mojibake.
  - **A pathological extension no longer defeats truncation.** `"x." + "a" * 200`
    left the stem limit at 1 and returned all 202 bytes untruncated.
  - **Trailing whitespace/dots are stripped after truncating, not before**, since
    truncation can land on a space — which Windows drops and the safety check
    rejects.
  Repaired names differ from before for these inputs (e.g. `aux.gcode.3mf` now
  becomes `_aux.gcode.3mf`), so a re-download may land under a new name. Ordinary
  names such as `USB-C Cover.stl` are untouched, and `#`/`%` remain legal.
- `slice --list-settings` writes its listing to **stdout** instead of stderr, one
  key per line and unwrapped. It went through `logger.info`, so the obvious usage
  — `plate slice --list-settings | grep layer_height` — silently matched nothing,
  and Rich wrapped long values such as `description` across lines, defeating
  `grep` even when stderr was captured. The header and closing hint stay on stderr
  as human chrome, so redirecting stdout to a file yields only data. `--json`
  output is unchanged.
- `plate setup` no longer silently deletes config keys it does not manage.
  It rebuilt `config.json` from scratch, so re-running it for an unrelated reason
  dropped hand-added settings — `camera_port`, the `*_timeout` tunables, and
  security opt-ins such as `camera_direct_only`, which looked enabled afterwards
  but was not. Setup now preserves unmanaged keys and lists the ones it kept.
  Keys it *does* manage stay authoritative, so switching an inline `access_code`
  to an `access_code_file` still removes the plaintext secret, and declining
  `insecure_tls` still turns it off.

## [0.3.0] - 2026-07-26

### Added
- `tests/fixtures/cube.stl`, a 20 mm ASCII-STL cube — the only model committed
  to the repo (`*.stl` / `*.3mf` remain gitignored, with a narrow negation for
  `tests/fixtures/`). Gives `job` / `print` something to exercise by hand
  without dropping a stray model into the tree.
- AGENTS.md now states the stdout/stderr contract for `--json` (envelope on
  stdout, Rich logs and `-v` diagnostics on stderr; parse stdout only) and warns
  agents to confirm whether they are running an installed `plate` or the
  checkout before reporting behaviour.
- `docs/troubleshooting.md`: a symptom-keyed troubleshooting guide organised
  around the errors the CLI emits (MQTT/FTPS connectivity, cert-pin mismatches,
  OrcaSlicer and profile paths, camera/Docker, SSRF-blocked downloads, config
  location). Linked from the README, the user guide, and the bug-report
  template; ships in the sdist.
- `tests/test_docs_links.py`: checks that cross-doc GitHub links resolve to real
  repo paths and that every in-page anchor in the troubleshooting guide matches a
  real heading.
- README: a "How it compares" section describing adjacent cloud-free Bambu
  projects and when to use them instead.
- Printer error codes are now shown in hex as well as decimal (e.g. `Print failed
  with error code 83935248 (hex 0x0500C010)`), and JSON error envelopes gain an
  additive `printer_error_code_hex` field. Bambu documents these codes in hex.
- `tests/test_docs_consistency.py`: guards against version drift in README /
  `docs/api.md` / the bug-report template, and against `docs/manual.md` sections
  missing from its Contents list.
- `docs/manual.md` documents that Printables downloads are performed on the
  user's behalf, subject to Printables' terms and each model's own licence.

### Changed
- The in-development version now carries a `.devN` suffix (`0.3.0.dev0`).
  Previously `main` advertised the same version as the last PyPI release while
  behaving differently — `plate --version` could not distinguish a source build
  from the release, which made bug reports ambiguous. Drop the suffix when
  tagging.
- `docs/manual.md`: the OrcaSlicer section now covers per-OS installation, the
  exact auto-detected default paths, and how to override them.
- platecli now identifies itself honestly when talking to Printables:
  requests carry `User-Agent: platecli/<version> (+https://github.com/DLANSAMA/platecli)`
  instead of impersonating Chrome, and the forged `Origin`/`Referer` headers
  are gone. Verified against the live Printables GraphQL API. Generic
  user-supplied download URLs keep a browser-compatible User-Agent for CDN
  compatibility, now with the honest `platecli/<version>` token appended.
- Outbound HTTP is throttled to at most one request per second per host, and
  `429`/`503` responses are retried while respecting `Retry-After` (clamped to
  30 s, at most two retries).
- README: stated the OrcaSlicer and Python 3.9+ prerequisites, qualified non-P1
  printer support as best-effort, clarified that `plate snapshot` grabs P1/A1
  cameras directly while X1-series needs the Docker streamer, and added
  unattended-printing safety and maintenance-expectations sections.
- Removed hardcoded version strings from README, `docs/api.md`, and the bug-report
  template; the version is single-sourced from `pyproject.toml`.
- Refreshed measured test/coverage numbers in `docs/quality-roadmap.md` and
  `docs/test-backlog.md` (758 tests, 84.03%).
- `AGENTS.md` retitled to the public product name.
- `docs/api.md`: the `pause.json` / `resume.json` bullets now describe both the
  success and the `confirmation_required` shape, matching the dual schemas.
- CI runs weekly on a schedule (external drift: firmware, Printables API,
  OrcaSlicer, new CVEs) and pins ruff/mypy/bandit/pip-audit versions.
- Dependabot config added for GitHub Actions and uv dependencies.
- New `docs/releasing.md` with the yank/rollback runbook.

### Changed (BREAKING)
- `pause` and `resume` now require `--confirm`, matching `stop`/`print`/`gcode`/`delete`.
  Pausing mid-print parks a hot nozzle over the part; resuming an abandoned print
  restarts motion unsupervised. Without `--confirm` they now refuse with exit code `5`
  and (with `--json`) `"status": "confirmation_required"`. Scripts calling
  `plate pause` / `plate resume` must add `--confirm`.
- `print` without `--confirm` now exits `5` (`EXIT_COMMAND_ERROR`) instead of `0`.
  The JSON payload is unchanged (`"status": "confirmation_required"`). This aligns it
  with `stop`/`gcode`/`delete` and with the exit-code table in `docs/api.md`; a script
  that treated exit `0` as "print started" was already silently wrong.

### Fixed
- **`scripts/bambu.py` — the documented "run from a source checkout without
  installing" entrypoint — never worked.** Python puts the script's own
  directory (`scripts/`) on `sys.path`, not the repo root, so it died with
  `ModuleNotFoundError: No module named 'bambu_cli'` on any clean checkout. It
  now prepends the repo root before importing. This mattered more than it looks:
  with the shim broken, the only way to run the CLI was an installed `plate`,
  which is usually an older release than the checkout — so contributors and
  agents were reporting the *released* behaviour as if it were the source's.
- **`scripts/clean_artifacts.py` no longer deletes the developer's `.venv`.**
  The script appended `.venv` to its removal list whenever `GITHUB_ACTIONS` was
  unset — i.e. on every local run — and removed it with `ignore_errors=True`. On
  Windows any locked file (a running `python.exe`) left a *partially* deleted
  virtualenv, after which every `uv run` failed with `No pyvenv.cfg file` and
  exit code 106, recoverable only by hand. Nothing warned about this, and the
  name "clean_artifacts" does not suggest destroying the dev environment. The
  deletion also served no purpose: `tests/release_readiness_smoke.py` skips any
  path containing `.venv`, so a present `.venv` was never flagged. `.venv` is now
  opt-in via `--venv` / `--all`, confirmed interactively (`-y` to skip), and the
  walk no longer descends into `.git`, `.venv`, `venv`, `.claude` or
  `node_modules`. Removal is verified instead of best-effort: a surviving path is
  reported with recovery steps and a non-zero exit. Adds `--dry-run`, a docstring,
  `argparse --help`, and `tests/test_clean_artifacts.py`. CI's invocation is
  unchanged and never passed `--venv`.
- **`job` now validates print options on every path, not just under `--confirm`.**
  `_run_job` only checked `--use-ams` / `--ams-mapping` when `--confirm` was passed
  and `--upload-only` was not, so the two paths agents use as a pre-check both
  reported success for flags that would later be rejected. `job --dry-run
  --ams-mapping 0,1` returned `dry_run_local_skipped` even though the same flags
  fail without `--dry-run` — inconsistent with `--infill`, which was already caught
  in dry-run. Worse, `job --upload-only --ams-mapping 0,1` uploaded and then handed
  back a `next_command` of `["print", …, "--ams-mapping", "0,1"]` that `print`
  rejects with exit `5`, so an agent following the documented handoff hit a
  guaranteed failure *after* a real upload. Validation now runs for any supplied
  print option and still passes when none are given.
- **`status` no longer returns a partial MQTT delta as if it were a full state
  snapshot.** The printer publishes incremental updates on the `report` topic and
  only sends the complete state in reply to `pushall`, but `status` returned
  whichever message arrived first. Mid-print that was intermittently a single
  `nozzle_temper` reading, so `plate --json status` emitted a `printer` object
  with no `gcode_state`, `mc_percent`, or `layer_num` — a random `KeyError` for
  any agent reading those fields. Report messages are now merged into one
  accumulated state and `status` keeps waiting (re-issuing `pushall` on each
  retry, honouring the existing timeout and retry count) until the state is
  complete. If only deltas ever arrive, it now fails with a clear error naming
  the missing keys and exit code `6` instead of emitting an incomplete object.
  `doctor` and `print --dry-run`, which use the reply only as a liveness probe,
  still accept the first message.
- `status --monitor` merges deltas the same way, so a temperature-only update no
  longer streams as `"gcode_state": "UNKNOWN"` at 0% mid-print.
- **`setup` and `--migrate-access-code` no longer fail outright when the config
  directory is behind filesystem virtualization.** Windows MSIX/AppContainer
  redirection of `%APPDATA%` makes `os.replace` report `ERROR_NOT_SAME_DEVICE`
  (`WinError 17`) even for two paths in the *same* directory, so every config and
  access-code write raised `Could not migrate access code: [WinError 17] ...` and
  platecli could not persist configuration at all on such a machine. The atomic
  temp-file-plus-rename path is unchanged and still the default; only on that
  specific errno (`EXDEV` / winerror 17) does it fall back to writing the file in
  place, and it warns that the write is not crash-safe. The fallback writes the
  target directly rather than copying the temp file over it, so a secret is never
  left in a second location. Reproduced and verified against a real redirected
  `%APPDATA%\bambu`.
- **OrcaSlicer auto-detection now finds stock Windows installs.** The current
  Windows installer lays the binary down as `orca-slicer.exe`, but detection only
  probed `OrcaSlicer.exe`, so `plate setup` missed every default install and users
  had to set `orca_slicer` by hand. Both names are now probed under each install
  root (hyphenated first), plus a `PATH` lookup for custom locations. Found on a
  real Windows box with OrcaSlicer 2.4.2.
- When no OrcaSlicer exists anywhere on the machine, the `orca-slicer` /
  `profiles-dir` errors from `preflight`, `config validate`, and `slice` now append
  a ready-to-run install command for the host platform (`winget` / `brew` /
  `flatpak`) instead of only suggesting a config edit — there is nothing to point
  the config at until something is installed. When an install *is* present, the
  existing "detected at <path>" hint still wins.
- `tests/live_printer_smoke.py` now decodes CLI subprocess output as UTF-8 instead of
  the platform default. On a Windows box with a cp1252 codepage the harness's reader
  threads died with `UnicodeDecodeError` on the CLI's emoji output, losing stdout/stderr
  while the run still reported success. `tests/agent_cli_smoke.py` already carried this
  fix; the live harness had been missed.
- README, AGENTS.md, SECURITY.md, docs/api.md, and docs/manual.md no longer claim a
  universal `--confirm` gate that `pause`/`resume` did not implement; `--confirm` is
  now documented as a deliberate-action gate rather than an authorization boundary.
- `docs/schemas/pause.json` / `resume.json` accept the `confirmation_required` status.
- Filenames containing square brackets (e.g. `part[v2].stl`, common in Printables model titles) no longer crash the CLI or get silently truncated in log output — the Rich log handler no longer parses log text as markup.
- `--json` now always writes a parseable error envelope to stdout: the JSON envelope is emitted before the human-readable log line, so a logging failure can no longer leave stdout empty.
- The envelope-before-log ordering now covers the whole package (`commands/`,
  `camera`, `download/`, `slicer/`, `setup_cmd/`), not just `cli.py`. Every log call on
  an error path now also routes through the shared `logging_utils.safe_log_error`, which
  degrades to a bare stderr write instead of propagating, so a handler that raises while
  rendering a user-controlled string can no longer swallow the `--json` envelope or
  replace the real `BambuError` with a logging traceback.
- `plate doctor`'s reported `camera_snapshot_note` (and `camera.py`'s snapshot
  docstring) claimed P1P/P1S snapshots go through the BambuP1Streamer container.
  It is the reverse: P1/A1-class cameras are captured directly with no Docker,
  and the container is the X1-series fallback.
- `plate preflight` now says what to do when `orca_slicer` / `profiles_dir` are not
  configured, instead of printing `OrcaSlicer not found at` with a blank path.
- Contributor setup uses `uv sync --extra test`, so the documented test command works
  on a fresh clone (`uv sync` alone does not install pytest).
- Config and access-code writes are now atomic (temp file + fsync + rename), so a crash
  mid-write can no longer truncate `config.json` or the access-code file. `config.json`
  also keeps a `.bak` of the previous file; access-code files are written atomically at
  0600 but without a backup copy (fewer copies of credentials on disk). Mode stays `0600`.
- `plate slice` now says what to do when `orca_slicer` is not configured at all, instead
  of reporting `OrcaSlicer not found at ` with a blank path.
- Device, file, print and G-code commands now emit the `--json` error envelope before
  writing the human-readable log line, so a failure in the logging layer can no longer
  leave stdout without a parseable envelope.
- **A UTF-8 byte-order mark on `config.json` silently voided the entire config.**
  PowerShell's `Set-Content -Encoding utf8`, Notepad's "Save as UTF-8", and most
  Windows editors write a BOM. `json.load` then failed, the error was swallowed,
  and every command reported `Printer IP is not configured. Please run 'plate
  setup' first.` — advice that would have overwritten the config the user was
  trying to repair. Config files are now read as `utf-8-sig`, which handles BOM
  and BOM-less files identically.
- A config that exists but fails to parse is no longer reported as *missing*.
  `load_config` always logs the real parse error, and `plate preflight` now says
  the file exists and could not be read rather than `Config not found at …`.
- `plate preflight`'s Docker check is now model-aware: it no longer warns P1/A1
  owners that "camera snapshots will be unavailable" when those printers capture
  directly over the printer's TLS camera port. (The matching `doctor` note was
  already corrected; this was the remaining copy of the same wrong claim.)
- `bambu_cli/bambu.py` looks up `reconfigure` via `getattr`, fixing the sole
  outstanding mypy error (`TextIO` has no `reconfigure`) without changing the
  Windows encoding hardening it performs.
- `.gitignore` now ignores `result.json`, the slice-result file OrcaSlicer's CLI
  drops in the working directory on every `plate slice`. The existing entry read
  `results.json` (plural) and never matched, so the file showed up as untracked
  in every working tree after a slice.

### Security
- **`plate doctor` no longer prints your printer's LAN IP or full certificate
  SHA-256 in its human output by default.** doctor output is routinely pasted
  into issue reports and recorded into the README/PyPI demo GIFs. The IP now
  reads `<redacted>`, and once a cert is pinned doctor prints a hex-free match
  confirmation instead of the fingerprint. Pass `-v`/`--verbose` to see both.
  The full fingerprint is still printed when the cert is *not* yet pinned (you
  need it to pin), the MQTT-failure message still echoes the configured IP so a
  typo is diagnosable, and the `--json` contract is unchanged.
- The bug-report template now asks for `plate doctor --json` (which redacts the
  LAN IP) instead of the human output.
- All GitHub Actions are pinned to immutable commit SHAs, enforced by
  `tests/ci_workflow_smoke.py`. Notably `pypa/gh-action-pypi-publish` was
  tracking the mutable `release/v1` branch in the job that holds the PyPI
  trusted-publishing `id-token: write` permission.
- Releases now re-run the full CI matrix on the tagged commit before publishing,
  so a tag on a red commit can no longer reach PyPI.
- The four demo GIFs committed to the repo (`docs/demo-{dark,light}.gif`,
  `docs/doctor-{dark,light}.gif`) previously had the maintainer's printer LAN IP
  and full certificate SHA-256 **rasterised into the frames**, where no
  code-level redaction could reach them. The GIFs are embedded in README.md and
  docs/manual.md and served from raw.githubusercontent.com, making them the most
  widely-read copy of that data. Re-recorded against the doctor redaction from
  #61; the fingerprint now shows a hex-free match confirmation and the IP reads
  `<redacted>`.

## [0.2.2] - 2026-07-24

### Added
- `plate snapshot --unique`: timestamped output filenames
  (`printer_snapshot_20260724T195820Z.jpg`) so repeated captures never
  overwrite each other; composes with `--output` by inserting the stamp
  before the extension. Designed for AI-agent workflows.
- Snapshot `--json` output now includes `captured_at` (ISO-8601 UTC) and
  `sha256` (digest of the JPEG bytes) so callers can verify a capture is
  genuinely new. Additive fields; `docs/schemas/snapshot.json` updated.
- Camera-snapshot guidance for agents in `AGENTS.md` and a Camera snapshots
  section in `docs/manual.md`.

## [0.2.1] - 2026-07-24

### Fixed
- **Slice temperature safety now covers process-section overrides**: nozzle/bed
  temperature keys passed via `--set` or the `"process"` object of
  `--settings-json` are validated against the same printer-safety bounds as
  filament overrides (previously only the filament path was checked).
- `plate doctor` honors `--network-timeout` for its MQTT, FTPS, and version
  probes (previously hardcoded 5 s with silent retries taking ~23 s), and no
  longer retries the MQTT check.
- Deprecation and setup messages referenced the pre-rename `bambu setup`
  command; they now correctly say `plate setup`.
- The headless (non-TTY) setup error now includes a copy-pasteable
  non-interactive example command.

### Added
- `docs/schemas/status.json`: published JSON Schema for static
  `plate status --json` output (the monitor stream already had
  `status_event.json`), validated in contract tests.
- Community files: code of conduct, issue forms (bug report asks for
  `plate doctor` output), and a pull-request template.

### Changed
- README restructured into a concise landing page; full technical
  documentation moved to `docs/manual.md` (ships in the sdist, linked from
  the PyPI sidebar via the new `Documentation` project URL).
- Quickstart examples use a real Printables model (3DBenchy) instead of a
  placeholder URL.
- Repo hygiene: `pytest.ini` and `.coveragerc` folded into `pyproject.toml` (`[tool.pytest.ini_options]`, `[tool.coverage.*]`); removed the `.jules/` bot-notes directory. Test/coverage behavior unchanged; sdists still carry the full test config via `pyproject.toml`.

## [0.2.0] - 2026-07-23

### Changed
- **Project renamed to `platecli`; the installed command is now `plate`** (was
  `bambu-cli`, published as `bambu-local-cli`). The rename removes the vendor
  name from the project branding; platecli remains an unofficial tool for
  Bambu Lab printers and is not affiliated with Bambu Lab. The internal Python
  package (`bambu_cli`), environment variables (`BAMBU_*`), and config path
  (`~/.config/bambu/`) are unchanged, so existing configs keep working —
  only the command you type changes. The old PyPI release `bambu-local-cli`
  0.1.0 is yanked to point users at `platecli`.

## [0.1.0] - 2026-07-18

Initial development version: LAN-mode printer control (MQTT/FTPS), one-shot `job`/`send` orchestration, OrcaSlicer integration, guided setup with mDNS discovery, camera snapshots, SSRF-safe downloads with Printables support, simulation mode, and agent-facing `--json` output.

### Documentation
- Full doc truth pass (2026-07-17 audit): aligned **AGENTS.md**, **CONTRIBUTING.md**,
  **SECURITY.md**, **README.md**, **docs/api.md**, **docs/quality-roadmap.md**,
  **docs/test-backlog.md**, live/mutation docs. Corrected stale claims (mypy residual
  blocklist, ≥98% coverage). Expanded config reference in README; security known
  limitations (camera Docker bind, pin soft-fallback, HTTP downloads, pause/resume).
  Architecture grade noted as **A−** until domain→`cli` helper extraction lands.
  Honest metrics: ~618 non-live tests, ~82% coverage, CI floor 81, target 92 for A+/1.0.
- **Packaging doc policy:** PyPI sdist ships only user/agent docs (`README`, `AGENTS`,
  `SECURITY`, `CHANGELOG`, `docs/api.md`, `docs/schemas/*`). Contributor planning docs
  (`CONTRIBUTING`, quality-roadmap, test-backlog, mutation/live-smoke) stay GitHub-only;
  enforced by `MANIFEST.in` + package_contents forbidden list. Wheel remains runtime-only.

### Security
- **Camera streamer now binds loopback by default.** `camera_port` defaults to `127.0.0.1:1985:1984` (was `1985:1984`), so the BambuP1Streamer container no longer publishes the unauthenticated printer camera feed on all host interfaces (`0.0.0.0`). Set `camera_port` to `0.0.0.0:1985:1984` to deliberately restore LAN access. An **already-running** container keeps its old binding until recreated — run `docker rm -f bambu_camera` (the CLI now warns when it detects a running container still bound to a non-loopback interface). `camera_port` is also validated, and the localhost stream URL is now derived correctly from host-qualified specs (`[HOST:]HOSTPORT:CONTAINERPORT`).

### Fixed
- **Camera pin fail-open:** a `cert_fingerprint` **mismatch** during the direct P1/A1 camera grab now hard-aborts `snapshot` (exit 2) instead of being swallowed by the broad fallback handler and silently retried through the Docker streamer, which connects without honoring the pin. A *missing* pin still legitimately falls through to the streamer (X1 path).
- **Camera socket fd leak:** the direct-grab TLS socket is now closed via the wrapped `SSLSocket` (which owns the fd after `wrap_socket` detaches it) rather than the detached raw socket, so a successful snapshot no longer leaks an fd / emits a `ResourceWarning`.
- Global `--json` placed *before* the subcommand is now honored by `status`, `light`, `pause`, and `resume` (they re-declared `--json` with an implicit `False` default that clobbered the global flag, so `bambu-cli --json status` silently emitted nothing).
- `--allow-private-ips` now actually enables private/LAN downloads for that invocation (it was parsed but never applied to runtime settings).
- `load_access_code` and domain handlers raise structured `BambuError` / `abort` instead of calling `sys.exit` (process exit is CLI entry only).

### Changed
- Release workflow now creates the GitHub Release only after the PyPI publish succeeds (build → publish → release job chain).
- Sdists include `pytest.ini` so the shipped test suite runs with the project's marker/coverage config.
- Simulation mode (`--sim status`) reports representative bed/nozzle targets, fan speed, and WiFi signal instead of `?` placeholders.
- The missing-config error now names the exact command: ``Please run `bambu-cli setup` first.``
- `VERSION` is resolved from package metadata / `pyproject.toml` only (no duplicate string in `constants.py`).
- MQTT status-monitor teardown no longer uses a bare `except:`.
- Removed `@mockable` / test-awareness indirection from production code.
- CI coverage floor enforced at **81%** (`--cov-fail-under=81`, raised from 79; multi-OS minimum — Linux ~82.3% / Windows ~81.9% branch total); single pytest path; blocking purity greps for `sys.exit` / `@mockable` / Mock branches. (Further ratchet toward the 92% A+ target remains Phase C work in `docs/quality-roadmap.md`.)
- Package renamed to `bambu-local-cli` for PyPI publication (the `bambu-cli` name on PyPI belongs to an unrelated project). The installed command remains `bambu-cli`.
- Wheels no longer bundle non-runtime files (`README.md`, `AGENTS.md` inside the package).

### Added
- **Full-surface slicer overrides.** `slice` (and `job`/`send`) accept `--set KEY=VALUE` / `--set-filament KEY=VALUE` (repeatable) and `--settings-json '{"process":{…},"filament":{…}}'` to override **any** of the 176 OrcaSlicer process/filament settings, not just the ~17 with dedicated flags. Unknown keys warn (with a "did you mean" suggestion) but still pass through. Temperature overrides are re-validated against the printer-safety bounds so `--set-filament nozzle_temperature=999` is refused.
- **Slicer setting discovery:** `slice --list-settings [--json]` dumps every settable process/filament key with an example value — the agent-facing way to learn the override vocabulary.
- Named slicer convenience flags for the common tuning knobs (sugar over the generic override machinery), each verified against a real slice: `--layer-height`, `--first-layer-height`, `--brim`, `--speed`, `--seam-position {nearest,aligned,back,random}`, `--ironing {none,top,topmost,solid}`, `--support-threshold`, `--fan-speed`, and `--flow-ratio`.
- JSON schemas under `docs/schemas/` and contract tests in `tests/contracts/`.
- `docs/quality-roadmap.md` scoreboard and residual coverage policy.
- TLS pin suite (`tests/test_tls_pinning.py`); SSRF / redirect residual coverage; security + contract pytest markers.
- PyPI trusted publishing on tagged releases (`v*`).
- `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, Changelog project URL.

### Tests
- CLI e2e coverage for `--allow-private-ips` wiring into `RuntimeContext` / netsafety.
- MQTT + FTPS certificate fingerprint pin match/mismatch (and deferred-handshake) suite.
- Expanded unit coverage for netsafety handlers, setup helpers, slicer pure paths, wizard guided flows.

### Removed
- `requirements.txt`, which duplicated the `dependencies` already declared in `pyproject.toml`. Install with `uv pip install -e .` (or `pip install platecli`) instead.

[Unreleased]: https://github.com/DLANSAMA/platecli/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/DLANSAMA/platecli/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/DLANSAMA/platecli/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/DLANSAMA/platecli/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/DLANSAMA/platecli/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/DLANSAMA/platecli/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/DLANSAMA/platecli/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/DLANSAMA/platecli/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/DLANSAMA/platecli/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/DLANSAMA/platecli/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/DLANSAMA/platecli/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/DLANSAMA/platecli/releases/tag/v0.1.0
