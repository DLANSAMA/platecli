# platecli — agent guide

Runs on Linux, macOS, and Windows.

**Command:** `plate` (installed via pipx/pip/uv). From a source checkout without installing: `python3 <repo>/scripts/bambu.py`. Confirm which build you're running with `plate --version` (unreleased builds carry `.devN`) before reporting behaviour, as installed releases can differ from the working tree.

- **Reading `--json`:** JSON envelope goes to **stdout**; Rich logs, progress, and `-v` diagnostics go to **stderr**. Parse stdout only — never merge streams.
- **Model fixture:** `tests/fixtures/cube.stl` (20 mm cube) is the one committed model (`*.stl`/`*.3mf` are gitignored). Use it for `job`/`print` exercises instead of creating stray files.
- **Agent commands:** Prefer `job`/`send`. Always ask the user before running any command with `--confirm`.
- **Human-only subcommands (no machine contract):** `go` and `tui` refuse `--json` and non-TTY stdin (exit `5`). Never drive/scrape them — `plate job <url> --confirm` is the machine path.

## Data handling & agent usage

- ZIP extraction and URL downloads enforce a 2048 MB safety limit via `--max-download-mb`; colliding files get numbered siblings (`model-1.stl`).
- Agent-facing JSON paths and path-bearing error messages compact the home directory to `~` and always use `/` separators (including on Windows).
- Agents may place `--json` before or after the subcommand (and `--printer <name>` as well); `plate --json --version` emits machine-readable version details. Target resolution: `--printer <name>` → `PLATE_PRINTER` → `default_printer` (or sole profile). Manage profiles with `plate setup --printer <name>` and `plate config list|use|remove|show|validate`.
- Slicing accepts meshes in the precedence order STL > STEP/STP > OBJ > 3MF > G-code. AMS slot mappings are zero-or-positive integers.
- **OrcaSlicer & profiles:** If missing, `preflight`/`slice` errors return platform install commands (AppImage `--appimage-extract` on Linux; Flatpak unsupported) or `detected_orca_slicer`/`detected_profiles_dir` when a real install exists on disk. OrcaSlicer 2.5.x packs profiles in `resources/profiles/BBL.opc` (unpacked into cache via `slicer/packed_profiles.py`, overridable via `PLATE_CACHE_DIR`; tested on 2.3.1 and 2.5.0–2.5.3; unknown formats return `newest_supported_orca`).
- JSON contracts: [docs/api.md](docs/api.md) and [docs/schemas/](docs/schemas/).

## Client architecture & invariants

- Core printer facade is `BambuPrinter` (`bambu_cli/printer.py`, FTPS + MQTT); instantiate via `get_printer()` / `RuntimeContext.printer()`, never by patching module globals. `bambu_cli/bambu.py` is a thin console entrypoint only; `cli.py` is the only module holding `sys.exit` (domain raises `BambuError`/`abort()`). Follow [CONTRIBUTING.md](CONTRIBUTING.md#writing-tests) for DI in tests.
- **TLS & secrets:** Set `insecure_tls = False` + `cert_fingerprint` (`tlspin.py`, fail-closed). Direct camera grab (port 6000) fails closed on pin mismatch/`SSLError` and refuses to send the access code without a pin. Docker/RTSP camera streamer (no TLS verification) is opt-in only via `camera_allow_streamer`/`--allow-camera-streamer`. `doctor` prints the live fingerprint only when unpinned (or `-v`), redacts LAN IP without `-v`, and never prompts in `--json`/non-TTY mode. Config and `access_code_file` tighten to `0600` on POSIX.
- **Complete status & held MQTT:** `printer.status()` merges MQTT deltas until `gcode_state`, `mc_percent`, `bed_temper`, and `nozzle_temper` are all present, else raises `PrinterStatusIncomplete` (exit `6`); pass `require_complete=False` for liveness-only probes, and `fresh=True` to refuse a cached report (needed before a print start and when reading back a command's effect). Long-lived callers using `hold_mqtt()` must pair with `release_mqtt()` (CI runs `-W error::ResourceWarning`).
- **Layer boundaries (blocking CI — `scripts/check_layers.py`):** No upward imports (including function-local) and no sideways imports between rank-30 adapters (`protocols/`, `slicer/`, `printables/`). Push shared helpers down to rank 10 (`fsutil.py`, etc.). `ALLOWED` stays empty.
  ```
  70 cli.py (only sys.exit)             80 bambu.py (__main__ shim)
  50 commands/ interactive/ tui/        45 job/          40 download/ setup_cmd/
  35 printer.py                         30 protocols/ | slicer/ | printables/  <- no sideways imports
  25 cliparse.py                        20 utils config context netsafety ams
  15 mesh/ (pure stdlib geometry)
  10 constants errors paths logging_utils argutils jsonio tlspin fsutil contracts printer_models report_compat
  ```
- **Sealed adapters:** `bambu_cli.printables.client` is `SEALED` in `check_layers.py`; third-party integrations go behind an adapter that returns typed results (`PrintablesAdapter.resolve()`) and never leaks exceptions (except `KeyboardInterrupt`/`SystemExit`).
- **Generated schemas (blocking CI):** Never hand-edit `docs/schemas/*.json`. Edit frozen dataclasses in `bambu_cli/contracts/` and run `python scripts/gen_schemas.py` (`--check` in CI). Pydantic is dev/build-only (`[test]`, 3.10+); runtime never imports it and `emit_json` stays the redacting serializer.
- **Derived inventory & typing:** `setuptools`, `scripts/syntax_smoke.py`, and `scripts/cli_help_smoke.py` auto-discover modules/commands — never hand-maintain parallel lists. `mypy -p bambu_cli` checks the entire package with `check_untyped_defs = true` and zero excludes.
- **MQTT facade:** `protocols/mqtt.py` is a facade over `mqtt_tls`/`mqtt_cmd`/`mqtt_print`/`mqtt_monitor`/`mqtt_session`; put new MQTT logic in those siblings.

## Printer models & dual-nozzle limits

`bambu_cli/printer_models.py` (`PRINTER_MODELS`) is the single source of truth for printers (adding a printer = one row). Only P1P, P1S, and contributor-verified A1 are hardware-tested — never describe other models as hardware-tested.
- **Dual-nozzle models (H2D, H2D Pro, H2C, X2D) are monitor-and-upload only:** `slice`, `print`, and `job`/`send` with `--confirm` (without `--upload-only`) fail closed with `EXIT_CONFIG_ERROR` (`failed_step: "config"` or `"slice"` via `job/predict.py` / `printer_models.py`), predicted identically in `--dry-run`.
- **2025 models without `sdcard_url`:** start via `ftp:///model/<file>` with integer `auto_bed_leveling`/`extrude_cali_flag`; `--quality draft` falls back to coarsest 0.28/0.24 mm preset; missing `min_orca` profiles report `"needs OrcaSlicer 2.5.0 or newer"`.
- **Developer Mode:** `report_compat.developer_mode` reads `fun` bit `0x20000000` (set = off) or `flag3` bit `0x10`; print-start fails immediately on `"verify failed"` or after `DEVELOPER_MODE_ACK_GRACE_S` (2 s) on `False` (`EXIT_PRINTER_ERROR`, `detail.cause: "developer_mode_off"`).
- **Chamber limit:** `MAX_CHAMBER_TEMP_C = 65` enforced on `M141`/`M191` in `plate gcode` and pre-sliced scans.

## Camera snapshots for agents

Always pass a fresh `--output` name or `--unique` to `plate snapshot`, and verify `sha256` and `captured_at` in `--json` before sending an image to a user so stale captures aren't reused. Never pass `--allow-camera-streamer` unless requested.

## Packaging & quality gates

- **Wheel:** `bambu_cli` runtime only. **Sdist:** runtime + tests/scripts + ship docs (`README.md`, `AGENTS.md`, `SECURITY.md`, `CHANGELOG.md`, `docs/{api,manual,troubleshooting}.md`, `docs/schemas/*`). Repo-only docs (`CONTRIBUTING.md`, `docs/quality-roadmap.md`, `docs/mutation-baseline.md`, `docs/live-printer-smoke.md`, `docs/releasing.md`, `docs/README.md`) are forbidden from sdist (`tests/package_contents_smoke.py`).
- **Gates (lint/type/security/smoke jobs run separately from pytest — green pytest doesn't prove them):**
  - Tests: `uv run python -m pytest tests/ -q -m "not live"` (CI coverage floor: `--cov-fail-under=92`, see [docs/quality-roadmap.md](docs/quality-roadmap.md))
  - Lint/Types/Security: `uvx ruff check bambu_cli`, `uvx ruff format --check bambu_cli`, `uvx mypy -p bambu_cli`, `uvx bandit -c pyproject.toml -r bambu_cli -ll`, CI `pip-audit`
  - Contracts & layers: `python scripts/gen_schemas.py --check`, `python scripts/check_layers.py`
  - Smokes (not pytest): `syntax`, `cli_help`, `ci_workflow`, `python_compat`, `dependency_resolution`, `release_readiness`, `privacy`, `agent_cli` (see [CONTRIBUTING.md](CONTRIBUTING.md))
  - Live printer (opt-in only): `BAMBU_LIVE=1` + `BAMBU_LIVE_SOURCE` ([docs/live-printer-smoke.md](docs/live-printer-smoke.md)); ask before `--confirm` or `BAMBU_LIVE_PRINT_CONFIRM`.

## Security checklist ([SECURITY.md](SECURITY.md))

- Prefer `cert_fingerprint` (never `insecure_tls` unless insisted) and `access_code_file` over inline `access_code`.
- Downloads block private/loopback targets unless CLI-only `--allow-private-ips`.
- `--confirm` required (exit `5` without it) for `print`, `stop`, `pause`, `resume`, `delete`, `gcode`, `ams change`, `ams retry-load`, and `config remove` (`job`/`send` without `--confirm` upload only and exit `0` with `"uploaded_not_printed"`; `light` and `ams set` are exempt).
- Camera Docker streamer binds loopback (`127.0.0.1:1985:1984`) by default; feed is unauthenticated, so only expose on LAN deliberately.
