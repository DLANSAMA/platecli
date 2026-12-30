# platecli API Reference

The `plate` command provides structured JSON output for programmatic integration
(AI agents, scripts, CI). This document is the **human** contract; machine-checkable
schemas live in [`docs/schemas/`](schemas/).

## Enabling JSON output

Pass the `--json` global flag to any command to receive machine-readable JSON on
standard output (`stdout`). Log messages and warnings go to standard error
(`stderr`), so you can safely pipe `stdout` to `jq` or an agent context window.

`--json` may appear **before or after** the subcommand:

```bash
plate status --json
plate --json --version
# or without installing:
python3 scripts/bambu.py status --json
```

## Standard envelopes

### Success

```json
{
  "status": "ok",
  "command": "<command>"
}
```

Some commands use a more specific `status` string (`"sliced"`, `"downloaded"`,
`"saved"`, `"sent"`, `"confirmation_required"`, …). Schema files document the
allowed values per command.

### Error

Shared shape: [`schemas/error_envelope.json`](schemas/error_envelope.json).

```json
{
  "status": "error",
  "command": "slice",
  "error": "Timeout waiting for OrcaSlicer to finish.",
  "exit_code": 6,
  "failed_step": "slicer"
}
```

Job failures may use the superset [`schemas/job_error.json`](schemas/job_error.json)
(includes summary fields such as `would_slice`, `remote_name`, `printed`,
`next_command`, `recovery_hint`).

Path fields under the current home directory are compacted to `~` in agent JSON.
Local path fields always use `/` separators, on Windows too, so one envelope
never mixes separator styles; expand `~` to get an openable path.

## Exit codes

Stable for a given major version (`bambu_cli.constants`):

| Code | Constant | Meaning |
|------|----------|---------|
| 0 | `EXIT_SUCCESS` | Success |
| 1 | `EXIT_CONFIG_ERROR` | Missing/invalid config or required tool |
| 2 | `EXIT_NETWORK_ERROR` | Connectivity / MQTT / FTPS failure |
| 3 | `EXIT_FILE_ERROR` | Local file I/O |
| 4 | `EXIT_PRINTER_ERROR` | Printer reported error |
| 5 | `EXIT_COMMAND_ERROR` | Invalid usage / command refused |
| 6 | `EXIT_TIMEOUT` | Operation timed out |

**Refusal contract:** every command that causes physical printer motion or
destroys printer-side data — `print`, `stop`, `pause`, `resume`, `gcode`,
`delete` — refuses without `--confirm`, exits `5`, and (with `--json`) emits
`"status": "confirmation_required"` plus a `next_command` array. `job` / `send`
without `--confirm` is **not** a refusal: the download/slice/upload really
happened, so it exits `0` with `"status": "uploaded_not_printed"`.

**Sent but unacknowledged:** `gcode`, `stop`, `pause`, `resume` and `light` publish
their command once. If the printer's MQTT acknowledgement does not arrive in time,
the command may still have run, so it is never re-sent automatically: the error
exits `6` with `failed_step: "mqtt"`, `"sent": true`, `"acknowledged": false` and
`next_command: ["status", "--json"]`. Check the printer state before sending it
again. An exit `2` with `"sent": false` still means nothing reached the printer.

For `pause`, `resume`, `stop` and `light`, the acknowledgement is not the result.
After sending, `plate` reads the printer's status until it shows the effect
(`PAUSE`; `RUNNING` or `PREPARE`; a stopped state; the chamber light's mode) and
only then reports success. If the effect does not show within about 8 reads, the
error exits `6` with `"sent": true`, `"confirmed": false` and `paused` / `resumed` /
`stopped` / `changed` set to `null`: not known, so neither `true` nor `false`.
`gcode` success means the printer accepted the line; it does not report whether
the line ran.

**Print refusals by model and mode:**

| Situation | Exit | `failed_step` | Notes |
|-----------|------|---------------|-------|
| Dual-nozzle printer (H2D, H2D Pro, H2C, X2D) asked to slice, `print`, or `job` / `send` with `--confirm` (without `--upload-only`) | `1` | `config` | Refused before any download, slice, upload or network work. `print` checks this before the `--confirm` gate, so it exits `1`, not `5`, even without `--confirm`. A `job` / `send` that only uploads is not refused |
| Print start (or its dry run) while the printer is not in `IDLE`, `FINISH`, `FAILED` or `STOP` | `4` | `print` | `detail.cause` is `"printer_busy"`, `"sent": false`. `job --confirm` checks before the upload and again before the start |
| Print start when the printer's state cannot be read | `2` | `print` | `detail.cause` is `"printer_state_unknown"`, `"sent": false` |
| Print start while Developer Mode is off | `4` | `print` | `detail.cause` is `"developer_mode_off"` |
| Print start never acknowledged | `6` | | The message adds a Developer Mode hint unless Developer Mode was seen on |

Domain code raises `BambuError` / `abort()`; only `cli.main()` calls `sys.exit`.

When a print fails with a printer-reported code, the error envelope carries both
`printer_error_code` (decimal, as the printer sends it) and `printer_error_code_hex`
(e.g. `"0x0500C010"`). Bambu documents HMS/print error codes in hex, so use the hex
form when looking a code up; the human-readable log line shows both.

## Schema inventory

| Schema file | Covers |
|-------------|--------|
| [`ok_envelope.json`](schemas/ok_envelope.json) | Generic success envelope |
| [`error_envelope.json`](schemas/error_envelope.json) | Generic error envelope |
| [`version.json`](schemas/version.json) | `--json --version` |
| [`status.json`](schemas/status.json) | `status --json` snapshot |
| [`status_event.json`](schemas/status_event.json) | `status --monitor --json` NDJSON events |
| [`doctor.json`](schemas/doctor.json) | `doctor` |
| [`preflight.json`](schemas/preflight.json) | `preflight` |
| [`config_cmd.json`](schemas/config_cmd.json) | `config show` / `validate` / `list` / `use` / `remove` |
| [`download.json`](schemas/download.json) | `download` success |
| [`file_list.json`](schemas/file_list.json) | `download` / `job` / `send --list-files` catalog |
| [`slice.json`](schemas/slice.json) | `slice` success |
| [`slice_list_settings.json`](schemas/slice_list_settings.json) | `slice --list-settings` |
| [`orient.json`](schemas/orient.json) | `orient` (ranked faces, selected pose) |
| [`preview.json`](schemas/preview.json) | `preview` (PNG sheet written) |
| [`job_ok.json`](schemas/job_ok.json) | `job` / `send` success / dry-run |
| [`job_error.json`](schemas/job_error.json) | `job` / `send` failure |
| [`print.json`](schemas/print.json) | `print` (incl. confirmation_required) |
| [`gcode.json`](schemas/gcode.json) | `gcode` |
| [`delete.json`](schemas/delete.json) | `delete` |
| [`light.json`](schemas/light.json) | `light` |
| [`pause.json`](schemas/pause.json) | `pause` |
| [`resume.json`](schemas/resume.json) | `resume` |
| [`stop.json`](schemas/stop.json) | `stop` (incl. confirmation_required) |
| [`ams_status.json`](schemas/ams_status.json) | `ams status` |
| [`ams_set.json`](schemas/ams_set.json) | `ams set` |
| [`ams_change.json`](schemas/ams_change.json) | `ams change` (incl. confirmation_required) |
| [`ams_retry_load.json`](schemas/ams_retry_load.json) | `ams retry-load` (incl. confirmation_required) |
| [`snapshot.json`](schemas/snapshot.json) | `snapshot` |
| [`upload.json`](schemas/upload.json) | `upload` success / `--dry-run` (`size_verified` is `false` when the printer answered neither FTPS `SIZE` nor a directory listing; `replaced` is `true` when a file of the same name was replaced and is absent when unknown) |
| [`files.json`](schemas/files.json) | `files` listing |
| [`setup.json`](schemas/setup.json) | `setup` summary (`cert_fingerprint` and `cert_fingerprint_source` = `given`/`kept`/`captured`; `config_backup` when a dated copy was saved; `reset_keys` when a different printer reset old settings; `warnings`) |
| [`migrate_access_code.json`](schemas/migrate_access_code.json) | `setup --migrate-access-code` |
| [`go.json`](schemas/go.json) | `go` error envelope (`--json` always errors) |
| [`tui.json`](schemas/tui.json) | `tui` error envelope (`--json` always errors) |

Every `--json`-emitting subcommand now has a dedicated schema. That is enforced,
not asserted: `tests/contracts/test_schema_validation.py` derives the subcommand
list from `build_parser()` and fails if any command lacks a schema, if a schema's
`$id` does not match its filename, if a schema file is unreferenced, or if this
table omits one. Payloads are validated against the published files, mostly from
real `--sim` invocations rather than hand-written fixtures.

Contract tests: `tests/contracts/test_schema_validation.py` and
`tests/test_json_contract_*.py`.

## Command payloads

### `version`

```json
{"status": "ok", "command": "version", "version": "X.Y.Z"}
```

`version` is the installed platecli release (the same string `plate --version`
prints); it is not a fixed value and is deliberately shown as a placeholder here.

Schema: [`version.json`](schemas/version.json).

### `status`

One-shot query returns printer state, temperatures, and a normalized AMS block:

```json
{
  "status": "ok",
  "command": "status",
  "printer": {
    "gcode_state": "IDLE",
    "mc_percent": 0
  },
  "ams": null,
  "developer_mode": null
}
```

`developer_mode` is a top-level key and is always present (`true`, `false` or
`null`), read from the printer's report. `false`: Developer Mode is off, so
`status` works but print starts and controls are refused or dropped, and the
human output warns about it. `true`: the report shows no authorization
requirement (Developer Mode is on, or the firmware predates authorization
control). `null`: the report does not say: it carries no usable `fun` or
`flag3`.

Reports from 2025 firmware can carry the nozzle, bed and chamber temperatures
packed under `device` instead of as `nozzle_temper`, `bed_temper` and
`chamber_temper`. `plate` unpacks them before it builds `printer`, so the same
keys appear whatever the firmware sends; a value the printer sends itself wins.

`ams` is either `null` (no AMS) or:

```json
{
  "active_tray": 1,
  "units": [
    {
      "id": 0,
      "humidity": 4,
      "temp": 28.5,
      "trays": [
        {"slot": 0, "type": "PLA", "color": "F2F2F2", "remain": 80, "empty": false, "active": false}
      ]
    }
  ]
}
```

`printer` is always a complete state snapshot. Envelope keys stay closed: firmware extras live under `printer`, not as siblings of `status` / `command`. The printer publishes incremental
deltas on its MQTT report topic and answers `pushall` with the whole state, so
`status` merges report messages and keeps waiting (re-requesting on each retry)
until `gcode_state`, `mc_percent`, `bed_temper`, and `nozzle_temper` are all
present. If the printer is too busy to answer with a full snapshot before the
timeout, `status` fails with exit code `6` and
`"failed_step": "status"` rather than emitting a partial `printer` object:

```json
{
  "status": "error",
  "command": "status",
  "exit_code": 6,
  "error": "Printer returned only partial status updates, never a full snapshot (missing gcode_state, mc_percent). It may be busy mid-print; retry the command.",
  "failed_step": "status",
  "detail": {"missing_keys": ["gcode_state", "mc_percent"], "received_keys": ["nozzle_temper"]}
}
```

### `status --monitor` (NDJSON)

Streams one JSON object per line until a terminal state. Schema:
[`status_event.json`](schemas/status_event.json).

```json
{"event":"update","command":"status","gcode_state":"RUNNING","mc_percent":42}
{"event":"terminal","command":"status","gcode_state":"FINISH","mc_percent":100}
```

The `terminal` event carries `job_seen`: whether a print was seen running. A printer
keeps reporting its last job's state, so a first report that is already terminal is
given 20 seconds for a print to start; if none does, the stream ends with
`"job_seen": false`.

| How it ended | Exit |
|--------------|------|
| `FINISH`; or `IDLE` with no print seen | `0` |
| `FAILED` or `STOP` (after the `terminal` event); or a print that was seen running and then went `IDLE` without reporting that it finished | `4` |
| Interrupted with Ctrl-C before a `terminal` event (`failed_step: "interrupted"`); the print may still be running | `5` |
| Connection lost for 60 s, or no report for 3 minutes; no `terminal` event | `2` |

Use `--sim` to exercise the shape without a printer.

### `doctor`

Runs connectivity checks and reports the live TLS certificate fingerprint.
Schema: [`doctor.json`](schemas/doctor.json). Serial and other secrets are redacted.

```json
{
  "status": "ok",
  "command": "doctor",
  "ok": true,
  "output": "/home/me/printer_capabilities.json",
  "printer_ip": "<redacted>",
  "certificate_fingerprint": "0123456789abcdef...",
  "developer_mode": null,
  "reported_model": "H2DPRO",
  "capabilities": { }
}
```

`output` appears only when `--output` names a file to write; without it no file is written and the capabilities are in the JSON itself. `capabilities.chamber_light` is `true` or `false` when the printer's own report lists lights, and `null` when it does not say.

`developer_mode` is the same tri-state as in `status` (`false` still exits `0`;
doctor warns). `reported_model` is the model key the printer's `get_version`
reply names in `product_name` (for example `H2DPRO`), or `null` when the
firmware reports no recognisable name. When it differs from the configured
`model`, doctor warns and suggests `plate setup --model <key>`.
`capabilities.camera_snapshot` and its note follow the configured model
(direct grab for P1, A1 and A2L; RTSP and the opt-in streamer for X1, P2S, H2 and
X2D; the H2 series also needs LAN Only Liveview on).

In interactive TTY (not `--json`), doctor may offer to write `cert_fingerprint`
into config when none is pinned. That prompt never runs in JSON or non-TTY mode.

### `preflight`

Local config/health checks without requiring a full live print path.
Schema: [`preflight.json`](schemas/preflight.json). Supports `--strict`.

### `slice`

Success after OrcaSlicer produces a valid `.gcode.3mf` with at least one non-empty `Metadata/plate_<n>.gcode` and logs no error (schema: [`slice.json`](schemas/slice.json)). An error-level line in OrcaSlicer's output fails the slice even when a file was written, except the known OpenGL and thumbnail noise of a headless run; the failure's `slicer_output` lists the lines:

```json
{
  "status": "sliced",
  "command": "slice",
  "file": "~/models/cube.stl",
  "path": "~/models/cube.gcode.3mf",
  "filename": "cube.gcode.3mf",
  "bytes": 4096,
  "step_converted": false,
  "orientation": {
    "mode": "auto",
    "changed": true,
    "turned": "180° about X",
    "rotation": [[1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, -1.0]],
    "face": 1,
    "rotations": [],
    "height_mm": 30.0,
    "size_mm": [40.0, 40.0, 30.0],
    "bed_contact_mm2": 1600.0,
    "overhang_mm2": 0.0,
    "stable": true
  }
}
```

`orientation` says how the model stood on the bed when it was sliced. `mode` is
`auto` (ranked face 1), `keep` (the file's own pose) or `face` (`--face N`);
without orientation flags it is the default the
[manual](manual.md#orientation-how-the-model-sits-on-the-plate) names. `rotations` lists
`--rotate` steps in the order they were applied. `changed` is true when platecli
rotated the model, `turned` says how in words (`null` when it lies as exported),
and `rotation` is the 3×3 matrix applied to the file's coordinates. Pass
`warning` on to the person when it is present: in `keep` mode a pose that rests
on a point or an edge (a failed slice then carries `next_command` with
`--orient auto`), or, as `mode: keep` without measurements, a file auto could not
read, a 3MF with several objects, or one over 64 MiB (unpacked, for a 3MF), which is then sliced as
exported. With `--json` nothing is drawn; `preview` with the same flags writes
the picture to a PNG. A pre-sliced 3MF reports `"presliced": true` and is never
re-oriented: `--orient auto`, `--face` or `--rotate` on one is refused with exit
`5`, `failed_step: validate` (no flags, or `--orient keep`, sends it as it is).
`--face` together with `--orient` is refused the same way.

Errors use [`error_envelope.json`](schemas/error_envelope.json). Missing profiles
errors may include `profiles_dir` and `detected_profiles_dir`. When OrcaSlicer's
packed profiles (`BBL.opc`, 2.5.x) cannot be read the error has
`failed_step: profiles`, `packed_profiles` (the file) and `newest_supported_orca`.

`slice --list-settings [--json]`: [`slice_list_settings.json`](schemas/slice_list_settings.json).

Without `--json`, the listing is written to **stdout** — one `[process]`/`[filament]`
key per line, unwrapped — so it can be piped or redirected. The header and the
closing hint go to stderr like other human chrome, which keeps a redirect to a file
free of anything but data:

```bash
plate slice --list-settings | grep layer_height
plate slice --list-settings > settings.txt
```

The listing omits G-code and script settings, because `--set`, `--set-filament` and
`--settings-json` refuse them (exit 5, `failed_step: validate`), along with printer
(machine) settings such as `printable_area` and any temperature outside the safety
bounds or not written as plain numbers.

### `orient`

`orient FILE [--orient auto|keep | --face N] [--rotate AXIS=DEG ...] --json` ranks
the faces the model can lie on and reports the pose the flags select, without
slicing anything (schema: [`orient.json`](schemas/orient.json)). It takes the same
orientation flags as `slice` and `job`, so the pose it reports is the pose they slice.

```json
{
  "status": "ok",
  "command": "orient",
  "file": "~/models/bracket.stl",
  "format": "stl",
  "triangles": 1204,
  "objects": 1,
  "as_exported": {"down": [0.0, 0.0, -1.0], "height_mm": 40.0, "size_mm": [60.0, 3.0, 40.0],
                  "bed_contact_mm2": 180.0, "overhang_mm2": 0.0, "stable": true, "rotation": [[1,0,0],[0,1,0],[0,0,1]]},
  "faces": [
    {"face": 1, "down": [0.0, 1.0, 0.0], "height_mm": 3.0, "size_mm": [60.0, 40.0, 3.0],
     "bed_contact_mm2": 2400.0, "overhang_mm2": 0.0, "stable": true, "rotation": [[1,0,0],[0,0,1],[0,-1,0]]}
  ],
  "selected": {"mode": "auto", "changed": true, "turned": "-90° about X", "face": 1, "rotations": [],
               "height_mm": 3.0, "stable": true},
  "rotation": [[1,0,0],[0,0,1],[0,-1,0]]
}
```

`faces` is best first (at most 8): face 1 is what `--orient auto` picks. `down` is
the direction, in the model file's own frame, that ends up facing the bed;
`rotation` is the 3×3 row-major rotation applied to the model as exported.
`stable` is false when the centre of mass does not sit over what touches the bed.
A pre-sliced 3MF is refused (exit `5`); a 3MF placing more than one object can be
ranked but not re-oriented (without flags its `selected` pose is `keep`).

### `preview`

`preview FILE [orientation flags] [--output PNG] --json` draws the selected pose
(from above and from the front) and every ranked face into one PNG, with
down-facing surface that needs support tinted (schema:
[`preview.json`](schemas/preview.json)). The default output is
`<model>_preview.png` beside the model. A name already taken gets `-1`, `-2`, and so on (`output` reports the file written); a file named with `--output` is written as named.

```json
{"status": "ok", "command": "preview", "file": "~/models/bracket.stl", "output": "~/models/bracket_preview.png",
 "width": 1200, "height": 786, "faces_shown": 6, "selected": {"mode": "keep", "changed": false, "rotations": []}}
```

### `download`

Schema: [`download.json`](schemas/download.json).

```json
{
  "status": "downloaded",
  "command": "download",
  "source": "https://example.com/model.stl",
  "normalized_source": null,
  "download_url": "https://example.com/model.stl",
  "path": "/tmp/model.stl",
  "filename": "model.stl",
  "bytes": 1024
}
```

Archive downloads may also include `archive_entry`. Errors redact `source` /
`download_url`. Private IPs are refused unless `--allow-private-ips`.

`download`, `job` and `send` never fetch from a model-sharing site (Printables,
MakerWorld, Thingiverse, Thangs, Cults, MyMiniFactory, Creality Cloud, or any
subdomain). Such a link, also with `--dry-run` or `--list-files`, fails before any
network access with exit `5`, `"failed_step": "validate"` and
`"detail": {"cause": "manual_download_required", "site": "Printables", "page_url": "...", "next_step": "plate job <path of the downloaded file>"}`.
A redirect that lands on one of those sites fails the same way. Other `detail.cause`
values on a URL download: `site_refused` (the server answered 401, 403 or 429; not
retried; `http_status`, and `retry_after` when sent), `not_a_file` (the address is a
web page), `insecure_redirect` (https redirected to http), `download_deadline`
(exit `2`; the whole download took longer than the 60 second download timeout plus
the size limit at 128 KiB/s).

`--list-files` (a [`file_list.json`](schemas/file_list.json) envelope) lists the
files of a ZIP. Its `source_kind` is `zip` or `file`; the `printables` value and the
`title` field were removed.

### `config`

`config show`, `config validate`, `config list`, `config use`, and `config remove`
share [`config_cmd.json`](schemas/config_cmd.json) (named `config_cmd` so the schema
is not blocked by a `config.json` gitignore).
`config remove` adds `removed_secret_file` when it deleted the profile's own access code file.

- **`show`** (secrets redacted): prints the full redacted `config.json`, or scopes
  output to one resolved profile when `--printer <name>` or `PLATE_PRINTER` is set
  (including `"printer": "<name>"`):

```json
{
  "status": "ok",
  "command": "config",
  "action": "show",
  "config_path": "~/.config/bambu/config.json",
  "config": {
    "printer_ip": "192.168.1.10",
    "access_code": "<redacted>"
  }
}
```

- **`validate`**: includes `checks[]`, `ok`, `errors`, `warnings`, `exit_code`,
  `strict`, and optional `printer` (when scoped via `--printer` / `PLATE_PRINTER`;
  otherwise validates all configured profiles in `printers`).
- **`list`**: lists configured printer profiles (`default_printer`, `printers[]`
  entries with `name`, `default`, `printer_ip`, `model`, `nozzle`, and
  `access_code_storage`).
- **`use <name>`**: sets `default_printer` in `config.json` and returns `printer`
  and `default_printer`.
- **`remove <name> --confirm`**: removes a named profile from `printers` and returns
  `removed`, `remaining_printers`, and `default_printer` (omitted when cleared
  because two or more profiles remain without a default, or zero remain). Without
  `--confirm`, exits `5` with `"status": "confirmation_required"`, `printer`, and
  `next_command: ["config", "remove", "<name>", "--confirm", "--json"]`.

### `job` / `send`

`send` is an alias of `job`.  
Success / dry-run: [`job_ok.json`](schemas/job_ok.json).  
Failure: [`job_error.json`](schemas/job_error.json).

Every `job` / `send` envelope (dry-run, success and failure) carries `plan_fingerprint`:
a SHA-256 of the printer serial, model and nozzle, the slicer and profile folder, the source, the content of a local source
file, and every slicing and print-start option (not `--confirm`, `--dry-run`, `--json`,
`--output` or `--threads`). Review a `--dry-run`, then pass its value to
`--expect-plan` on the real run. If the plan differs, the run exits `5`
(`failed_step: validate`) before anything is downloaded, sliced, uploaded or printed.
A local source is hashed again before the upload and before the print start, and a change
refuses the rest of the run. A source that cannot be read has no fingerprint.
A URL source is bound to the URL, not to the bytes it serves later. The fingerprint
shows that a run is the one that was reviewed; it does not show that a person reviewed it.

Print start requires `--confirm`. Without it, download → slice → upload still runs and the command exits `0` with `"status": "uploaded_not_printed"`; only the print step is withheld.

For a pre-sliced 3MF, `job` reads which plates carry G-code and prints plate 1,
or the only sliced plate when plate 1 is not sliced; `--plate N` chooses one.
The summary reports it as `plate`, and a `next_command` carries `--plate`. A 3MF
that holds a model but no sliced plate is a project, not a printable: `job`
slices it like an STL. A 3MF with neither is refused before upload (exit `3`,
`failed_step: validate`), as is a `--plate` that is not sliced (exit `5`).
`--plate` other than 1 is refused for a model that `job` slices itself.
When `--copies` spill onto more than one plate, `job --confirm` uploads the file but
starts nothing (exit `5`), because one start prints one plate; `plates` lists them.

`job` takes the same `--orient`, `--face` and `--rotate` flags as `slice`; when it
slices, the summary carries the same `orientation` object. On a printer-ready
source (a sliced 3MF or G-code) a flag that would turn the model is refused
before anything is uploaded (exit `5`, `failed_step: validate`); without flags
the file is sent as it is.

### `go`

`go` is the interactive guided-print wizard and has **no machine contract**: it
requires a TTY and drives real prompts. With `--json` it never runs the wizard —
it emits the error envelope in [`go.json`](schemas/go.json) (`exit_code` 5,
`failed_step` `parse`) and exits. Piped/non-TTY stdin is refused the same way.
Agents should use `job` / `send` with `--confirm` instead.

### `tui`

`tui` is the full-screen terminal UI (Textual, installed via the optional
`platecli[tui]` extra) and, like `go`, has **no machine contract**: it requires a
TTY. With `--json` it never launches — it emits the error envelope in
[`tui.json`](schemas/tui.json) (`exit_code` 5, `failed_step` `parse`) and exits.
Piped/non-TTY stdin is refused the same way. Without the extra installed it
aborts with `exit_code` 1 and an install hint. Agents should use `job` / `send`
with `--confirm` instead.

### `gcode`

Without `--confirm` (schema: [`gcode.json`](schemas/gcode.json)):

```json
{
  "status": "confirmation_required",
  "command": "gcode",
  "gcode": "G28",
  "sent": false,
  "next_command": ["gcode", "G28", "--confirm", "--json"]
}
```

After send: `"status": "sent", "sent": true`.

### `print`

Without `--confirm` (schema: [`print.json`](schemas/print.json)):

```json
{
  "status": "confirmation_required",
  "command": "print",
  "file": "cube.gcode.3mf",
  "printed": false,
  "next_command": ["print", "cube.gcode.3mf", "--confirm", "--json"]
}
```

`--plate N` prints `Metadata/plate_N.gcode` of the 3MF (default plate 1); the
success payload reports it as `plate`.

Print-start errors worth branching on:

- Dual-nozzle printers (H2D, H2D Pro, H2C, X2D): exit `1`, `"failed_step": "config"`,
  before the `--confirm` gate and before any network work. `job` / `send` give the
  same error up front when they would start a print (`--confirm` without
  `--upload-only`). A `job` / `send` without `--confirm` that has to slice is refused
  with exit `1` and `"failed_step": "slice"`, also before any download, slice or upload,
  and `--dry-run` predicts it. The exceptions are a `.3mf`, a ZIP holding a `.3mf`, and
  a URL whose path names no model file (an `?id=` link): their
  contents are unknown until the download or extraction, so one that needs slicing is
  refused after it.
- Developer Mode off: exit `4`, `"failed_step": "print"`, `"printed": false` and
  `"detail": {"cause": "developer_mode_off"}`. A reject with a reason that
  contains "verify failed" fires it at once. A report that says Developer Mode is off
  waits up to about 2 seconds for the printer's answer first, so a success acknowledgement
  that follows the report within that time still counts as success; it does not wait out
  the acknowledgement timeout.
- No acknowledgement in time, or the connection lost after sending: exit `6` with
  `"sent": true` and `"confirmed": false`. The print may have started, so check the
  printer before trying again. The message adds a Developer Mode hint
  unless the reports showed it on.

Printers without `sdcard_url` in the model table (every 2025 model) are started
with `ftp:///model/<file>` instead of `file:///sdcard/model/<file>`, and the
command carries integer `auto_bed_leveling` and `extrude_cali_flag` with
`vibration_cali` false. The payload for P1, X1 and A1 printers is unchanged.

**Plain `.gcode` files are not verified on hardware.** `print` starts every file
with the `project_file` command, which names a plate inside a 3MF. Whether Bambu
firmware starts a plain `.gcode` that way (or through the separate `gcode_file`
command) has not been confirmed on a printer, so `print` warns before sending one.
Prefer a sliced `.3mf`; an uploaded `.gcode` can always be started from the
printer's screen.

### `delete`

Without `--confirm` (schema: [`delete.json`](schemas/delete.json)):
`"status": "confirmation_required"`, `"deleted": false`.

### `stop`

Requires `--confirm` (same intent pattern as delete/print). Schema: [`stop.json`](schemas/stop.json).

Without `--confirm`: `"status": "confirmation_required"`, `"stopped": false`.
With `--confirm`: `"status": "stopped"`, `"stopped": true`.

### `light` / `pause` / `resume`

- [`light.json`](schemas/light.json): `"status": "light_changed"`, `"action": "on"|"off"`, `"changed": true`
- [`pause.json`](schemas/pause.json): dual success-or-confirmation envelope —
  `"status": "paused"` with `"paused": true` on success, or
  `"status": "confirmation_required"` with `"paused": false` plus `next_command`
  when `--confirm` is absent
- [`resume.json`](schemas/resume.json): dual success-or-confirmation envelope —
  `"status": "resumed"` with `"resumed": true` on success, or
  `"status": "confirmation_required"` with `"resumed": false` plus `next_command`
  when `--confirm` is absent

`pause` and `resume` require `--confirm` (since 0.3.0). Without it they emit
`"status": "confirmation_required"` with `"paused": false` / `"resumed": false`
plus `next_command`, and exit `5`. `light` does **not** require `--confirm`:
it changes no motion, thermal, or material state. See [SECURITY.md](../SECURITY.md).

### `ams`

Three subcommands. `ams set` does not require `--confirm` (metadata only);
`ams change` requires it (filament moves) and exits `5` with
`"status": "confirmation_required"` without it.

- [`ams_status.json`](schemas/ams_status.json): `"status": "ok"`, `"ams"`
  carries the same normalised view `status --json` puts under `ams` (null on
  printers without an AMS)
- [`ams_set.json`](schemas/ams_set.json): `"status": "ams_filament_set"`,
  `"unit"`, `"slot"`, `"tray_type"`, and `"set"` / `"applied"` — both true when
  the read-back saw every requested field (type, colour, temperatures) in the
  printer's report. AMS commands get no
  MQTT acknowledgement, so this read-back is the only confirmation;
  pass `--tray-info-idx` (the filament profile code, e.g. `GFA01` for Bambu
  PLA Matte) or the tested A1 firmware ignores the setting
- [`ams_change.json`](schemas/ams_change.json): dual envelope —
  `"status": "ams_tray_changed"` with `"changed"` and `"applied"`, both true when
  the printer reported the new active tray, or `"status": "confirmation_required"` with `"changed": false` plus
  `next_command` when `--confirm` is absent. Refused with exit `5` when it would
  feed cold: `--temp` (or, without it, the nozzle's current target) must reach the
  tray's minimum, or 170 °C when the tray does not say. When that tray is already the
  active one nothing is sent and the result is `"changed": false`, `"applied": true`. During a runout pause the tested
  A1 ignores the switch; use `ams retry-load` there
- [`ams_retry_load.json`](schemas/ams_retry_load.json): dual envelope —
  `"status": "ams_retry_load"` with `"resumed"` and `"applied"` (both true
  when the printer went back to printing: it auto-matched a backup spool —
  same filament type, nearest colour — and resumed), or
  `"status": "confirmation_required"` with `"resumed": false` plus
  `next_command` when `--confirm` is absent. The spool choice is the
  firmware's; verified live on the A1 with a BMCU reporting as AMS Lite

When the printer never shows the effect, all three exit `6` with `"sent": true`,
`"confirmed": false`, `"applied": false`, `null` for `set` / `changed` / `resumed`, and
`next_command: ["ams", "status", "--json"]`. `ams change` sends nothing and exits `4`
when the printer does not report the tray it was asked for, and so does `ams retry-load`
when the printer is not paused. Both send nothing and exit `2` (`failed_step: "mqtt"`)
when the printer does not answer.

### `snapshot`

Schema: [`snapshot.json`](schemas/snapshot.json) — `"status": "saved"`, `"output"`,
`"size_bytes"`, `"captured_at"` (ISO-8601 UTC), `"sha256"` (hex digest of JPEG bytes),
plus `method` (`direct`) or Docker-related fields when the streamer path is used.
Use `--unique` to get a timestamped filename so repeated captures never overwrite/confuse.
The Docker streamer path is opt-in (`--allow-camera-streamer` or
`camera_allow_streamer` in config); without it a failed direct grab is an error.
Agents should compare `sha256` / `captured_at` to verify a new frame was captured before
sending the image to a user.

## Global API flags

- **Printer selection** (multi-printer `printers` / `default_printer` in `config.json`):
  - `--printer <name>`: target a named printer profile (may appear before or after the subcommand; falls back to `PLATE_PRINTER` env var, then `default_printer` in `config.json`).
- **Timeouts** (also optional config keys):
  - `--network-timeout <seconds>`
  - `--slicer-timeout <seconds>`
  - `--command-timeout <seconds>`
  - `--upload-timeout <seconds>`
- **Security & confinement**:
  - `--allow-private-ips`: opt in to private/LAN model fetches (default deny). Not sticky config.
  - `--max-download-mb`: size cap for URL download and ZIP members (default 2048). A URL download also has an overall deadline: the 60 second download timeout plus the size limit at 128 KiB/s (exit `2`, `"detail": {"cause": "download_deadline"}`).
- **Simulation**:
  - `--sim`: no real printer traffic for supported paths.

## Support matrix

What CI and the maintainer actually run. Anything not in the "tested" column is
best-effort — same LAN protocols, not claimed hardware-verified.

| Axis | Tested | Best-effort / notes |
|------|--------|---------------------|
| OS | Linux (CI), macOS (CI), Windows (CI) | All three are first-class; Windows is the binding coverage leg |
| Python | 3.10, 3.12, 3.14 (CI) | Requires Python ≥ 3.10; 3.11/3.13 expected to work, not in the matrix |
| Printers | P1P and P1S on real hardware; A1 by a contributor (firmware 01.05.00.00) | Slice and print, unverified on hardware: X1, X1C, X1E, A1 mini, P2S, H2S, A2L. Monitor and upload only (slicing and print start are refused, exit `1`): H2D, H2D Pro, H2C, X2D (dual nozzle). The 2025 printers (P2S, H2S, A2L, H2D, H2D Pro, H2C, X2D) need OrcaSlicer 2.5.0 or newer, and their behaviour comes from OrcaSlicer 2.5.2's profiles and the open-source ha-bambulab and Bambuddy clients, not from hardware. `plate snapshot` is direct on P1, A1 and A2L; X1, P2S, H2 and X2D cameras need the opt-in Docker streamer, and the H2 series needs LAN Only Liveview on |
| Firmware | P1P on 01.09.01.00: `doctor` and `status` read it over MQTT and FTPS (checked 2026-11-09). A one-time `light` on/off was applied by the printer with no authorization message. Print start and motion were not re-checked on this firmware | A Bambu firmware update can break MQTT/FTPS without warning — run `plate doctor` after upgrades. Bambu's [January 2025 authorization update](https://blog.bambulab.com/firmware-update-introducing-new-authorization-control-system-2) restricts some LAN control (print start, motion, temperature) on firmware that enforces it; X1 came first and P/A series "at a future date". Which firmware enforces it on your printer is unverified here; `plate status` and `plate doctor` show it as `developer_mode`. That the printer accepts platecli's unsigned commands with Developer Mode on is what the open-source ha-bambulab and Bambuddy clients report; it has not been run on a printer that enforces authorization. The one hardware reading: the maintainer's P1P on firmware 01.09.01.00 sends `flag3` without the authorization bit (and no `fun`), so `plate status` and `plate doctor` show `developer_mode` true there, and its `get_version` `product_name` "Bambu Lab P1P" gives `reported_model` "P1P" |
| OrcaSlicer | hermetic stub in CI; real Orca on the maintainer's machine | Install via the platform command `plate` prints when it is missing |

Status is **Beta, pre-1.0**. Do not treat this matrix as a 1.0 support promise.

## Stability policy (1.0 intent)

JSON fields documented here and validated under `docs/schemas/` are part of the
agent contract. Fields may be **added** in minor releases. Fields may be
**removed or renamed** only after a deprecation window of at least one minor
release (or a major version bump). Exit codes in `bambu_cli.constants` are
stable for a given major version.

Config keys: prefer additive changes; deprecate with a warning (as with inline
`access_code`) before removal.

Machine-checkable schemas live in `docs/schemas/`. Contract tests under
`tests/contracts/` load those schemas against live CLI output.

## Related docs

- [AGENTS.md](../AGENTS.md) — agent architecture and safety
- [SECURITY.md](../SECURITY.md) — threat model
- [quality-roadmap.md](https://github.com/DLANSAMA/platecli/blob/main/docs/quality-roadmap.md) — quality scoreboard and what is left before 1.0 (on GitHub; not in the sdist)
