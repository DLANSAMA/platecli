"""Doctor health-check and optional cert-fingerprint pinning."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.commands.status import DEVELOPER_MODE_OFF_WARNING
from bambu_cli.config import CONFIG_PATH, _expected_fingerprint, get_network_timeout, load_config
from bambu_cli.constants import (
    EXIT_CONFIG_ERROR,
    EXIT_FILE_ERROR,
    EXIT_NETWORK_ERROR,
    FTP_ROOT_DIR,
)
from bambu_cli.context import RuntimeContext
from bambu_cli.errors import BambuError, PrinterStatusIncomplete, abort
from bambu_cli.logging_utils import logger
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.printer_models import PRINTER_MODELS, PrinterModel, model_for_product_name, resolve_model
from bambu_cli.report_compat import developer_mode
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import _ensure_parent_dir, _json_display_paths, _redacted_serial


def _offer_pin_fingerprint(
    fp, config_path, json_mode, interactive=None, printer_name=None
):  # pragma: no cover -- interactive TTY pin prompt
    """Offer to pin an unpinned printer cert fingerprint into config.json.

    Returns True only if the fingerprint was written. Silently declines (returns
    False) in ``--json`` mode or when the session is not interactive, so agent
    and non-TTY runs are never blocked on a prompt. Writes are atomic and 0600.
    """
    from bambu_cli.config import config_has_inline_secret, is_multi_printer_config, read_config_json
    from bambu_cli.setup_cmd.common import _scrub_config_backup, _secure_write_json

    if json_mode:
        return False
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive:
        return False
    try:
        answer = input("      Pin this fingerprint to config.json for MITM protection? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        logger.info("")
        return False
    if answer.strip().lower() not in ("y", "yes"):
        logger.info('      Skipped. Add "cert_fingerprint" to config.json later to pin it.')
        return False
    try:
        # utf-8-sig via the canonical reader: a BOM'd config the user just loaded
        # successfully must not silently decline the pin they opted into.
        cfg = read_config_json(config_path)
        has_inline_secret = config_has_inline_secret(cfg)
        if is_multi_printer_config(cfg):
            printers = cfg.get("printers")
            target = printer_name
            if not target and isinstance(printers, dict):
                raw_default = cfg.get("default_printer")
                if isinstance(raw_default, str) and raw_default in printers:
                    target = raw_default
                elif len(printers) == 1:
                    target = next(iter(printers))
            if not isinstance(printers, dict) or not target or not isinstance(printers.get(target), dict):
                raise ValueError(f"Printer profile {target!r} not found in config.json")
            printers[target]["cert_fingerprint"] = fp
        else:
            cfg["cert_fingerprint"] = fp
        _secure_write_json(config_path, cfg, backup=not has_inline_secret)
        if has_inline_secret:
            _scrub_config_backup(config_path)
    except (OSError, ValueError) as exc:
        logger.error(f"      Could not pin fingerprint: {_exception_for_message(exc)}")
        return False
    if printer_name:
        logger.info(f"      🔐 Pinned cert_fingerprint for '{printer_name}' in {_display_path(config_path)}.")
    else:
        logger.info(f"      🔐 Pinned cert_fingerprint in {_display_path(config_path)}.")
    return True


def _camera_note(model: PrinterModel | None, *, direct_only: bool, allow_streamer: bool) -> str:
    """Explain how ``plate snapshot`` reaches this printer's camera.

    The two camera types come from ``printer_models``: a direct grab (TLS on
    port 6000, no Docker) and an RTSP stream on port 322 that only the opt-in
    BambuP1Streamer container reads.
    """
    direct = "/".join(m.short_name for m in PRINTER_MODELS.values() if m.direct_camera)
    rtsp = "/".join(m.short_name for m in PRINTER_MODELS.values() if not m.direct_camera)
    if direct_only:
        note = (
            f"camera_direct_only is set: only the direct printer-camera grab is used ({direct}). "
            f"The BambuP1Streamer is refused, so snapshots from the RTSP-camera printers ({rtsp}) are "
            "unavailable until the option is unset and camera_allow_streamer is set"
        )
    elif not allow_streamer:
        note = (
            f"{direct} capture directly from the printer camera and need no Docker; "
            f"{rtsp} stream RTSP and need camera_allow_streamer (or --allow-camera-streamer) "
            "to use the optional BambuP1Streamer container"
        )
    else:
        note = (
            f"{direct} capture directly; camera_allow_streamer is set so the RTSP-camera printers "
            f"({rtsp}) can use the unpinned BambuP1Streamer if the direct grab fails"
        )
    if model is None or not model.direct_camera:
        h2 = ", ".join(m.short_name for m in PRINTER_MODELS.values() if m.key.startswith("H2") and not m.direct_camera)
        note += f". The H2 series ({h2}) also needs LAN Only Liveview turned on in the printer's LAN settings"
    return note


def _reported_model(modules) -> PrinterModel | None:
    """The model a ``get_version`` reply names in a module's ``product_name``."""
    if not isinstance(modules, list):
        return None
    for module in modules:
        if isinstance(module, dict):
            found = model_for_product_name(module.get("product_name"))
            if found is not None:
                return found
    return None


def _chamber_light_reported(status) -> bool | None:
    """Whether the printer's own report lists a chamber light; None when it reports no lights at all."""
    lights = status.get("lights_report") if isinstance(status, dict) else None
    if not isinstance(lights, list) or not lights:
        return None
    return any(isinstance(e, dict) and str(e.get("node", "")).strip().lower() == "chamber_light" for e in lights)


def cmd_doctor(args, ctx=None):
    """Health-check: auto-discover printer capabilities and verify configuration."""
    from bambu_cli.protocols.mqtt import probe_cert_fingerprint
    from bambu_cli.utils import emit_json

    ctx = ctx or RuntimeContext.for_request(args)
    simulation = bool(getattr(ctx, "simulation", False))
    json_mode = bool(_namespace_get(args, "json", False))

    def emit_doctor_failure(failed_step, exit_code, error, extra=None):
        if not json_mode:
            return
        payload = {
            "command": "doctor",
            "ok": False,
            "status": "error",
            "failed_step": failed_step,
            "exit_code": exit_code,
            "error": error,
        }
        if extra:
            payload.update(extra)
        emit_json(payload)

    cap_path = _namespace_get(args, "output")
    if cap_path:
        cap_path = _expand_path(cap_path)
    if cap_path and cap_path.startswith("-"):
        message = f"Invalid output path: {_path_for_message(cap_path)}"
        logger.error(message)
        emit_doctor_failure("validate", EXIT_FILE_ERROR, message)
        abort("", exit_code=EXIT_FILE_ERROR)
    try:
        if cap_path:
            _ensure_parent_dir(cap_path)
    except BambuError as exc:
        emit_doctor_failure(
            "validate",
            getattr(exc, "exit_code", None) or EXIT_FILE_ERROR,
            f"Could not prepare output path: {_path_for_message(cap_path)}",
        )
        raise

    logger.info("🩺 Running Bambu printer health check...")

    from bambu_cli.config import resolve_requested_printer

    requested_printer = resolve_requested_printer(args)
    if simulation:
        logger.info("   [1/4] Simulation mode enabled — using synthetic printer config (skipping config.json).")
    else:
        logger.info(f"   [1/4] Checking config at {_display_path(CONFIG_PATH)}...")
        try:
            if requested_printer is not None:
                load_config(printer_name=requested_printer)
            else:
                load_config()
            logger.info("   ✅ Config loaded successfully.")
        except BambuError as exc:
            raw_msg = str(exc).strip()
            message = raw_msg if raw_msg and not raw_msg.startswith("Command failed (exit ") else "Config check failed."
            logger.error(f"   ❌ {message}")
            emit_doctor_failure("config", EXIT_CONFIG_ERROR, message)
            abort("", exit_code=EXIT_CONFIG_ERROR)

    verbose = bool(_namespace_get(args, "verbose", False))

    def shown_ip():
        """Hide the printer's LAN address unless -v.

        doctor output is routinely pasted into issue reports and recorded into
        the README/PyPI demo GIFs, so the address is redacted by default. The
        user already knows their own IP; -v prints it for real debugging.
        """
        return ctx.settings.printer_ip if verbose else "<redacted>"

    printer = ctx.printer()
    net_timeout = get_network_timeout(args)

    def _check_mqtt():
        # Ask for a full snapshot first so Developer Mode and the model fields are read:
        # a periodic delta can beat the pushall reply and carry neither. A printer that
        # answers only with deltas (busy, mid-print) still proves MQTT works, so fall
        # back to the liveness probe and let it pass the check.
        try:
            try:
                st = printer.status(timeout=net_timeout, retries=0)
            except PrinterStatusIncomplete:
                st = printer.status(timeout=net_timeout, retries=0, require_complete=False)
            mods = printer.get_version(timeout=net_timeout) if st else None
            return st, mods, None
        except (BambuError, OSError) as exc:
            return None, None, exc

    def _check_ftps():
        try:
            with printer.get_ftp_client(timeout=net_timeout) as ftp:
                raw_fp = getattr(ftp, "peer_fingerprint", None)
                get_layout = getattr(printer, "storage_layout", None)
                layout = get_layout(ftp=ftp) if callable(get_layout) else None
                return (raw_fp if isinstance(raw_fp, str) and raw_fp else None), layout, None
        except Exception as exc:
            return None, None, exc

    hold_mqtt = getattr(printer, "hold_mqtt", None)
    release_mqtt = getattr(printer, "release_mqtt", None)
    if callable(hold_mqtt):
        hold_mqtt()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            mqtt_future = pool.submit(_check_mqtt)
            ftps_future = pool.submit(_check_ftps)
            status, modules, mqtt_error = mqtt_future.result()
            fp, storage_layout, ftps_error = ftps_future.result()
    finally:
        if callable(release_mqtt):
            release_mqtt()

    if not fp and not simulation:
        try:
            fp = probe_cert_fingerprint(ctx.settings.printer_ip, 990, timeout=net_timeout)
        except Exception:
            fp = None

    def log_pin_hint():
        if fp and not (ctx.settings.cert_fingerprint or _expected_fingerprint()) and not ctx.settings.insecure_tls:
            logger.info("      The printer uses a self-signed certificate. Pin it by adding to config.json:")
            logger.info(f'        "cert_fingerprint": "{fp}"')
            logger.info("      then re-run doctor.")
            logger.info("      Trust-on-first-use: a hostile LAN can poison this pin. Confirm it on the printer.")

    logger.info(f"   [2/4] Verifying MQTT connectivity to {shown_ip()}:{ctx.settings.mqtt_port}...")
    if mqtt_error is not None:
        message = f"MQTT connection failed: {mqtt_error}"
        logger.error(f"   ❌ {message}")
        log_pin_hint()
        extra = {"certificate_fingerprint": fp} if fp else None
        emit_doctor_failure("mqtt", EXIT_NETWORK_ERROR, message, extra=extra)
        abort("", exit_code=EXIT_NETWORK_ERROR)
    if status:
        logger.info("   ✅ MQTT connection established. Printer identified.")
        dev_mode = developer_mode(status)
        if dev_mode is False:
            logger.warning(f"   ⚠️  {DEVELOPER_MODE_OFF_WARNING}")
        elif dev_mode:
            logger.info(
                "   ✅ Printer does not ask for signed LAN commands (Developer Mode is on, or this firmware does not need it)."
            )
        elif verbose:
            logger.info("      Developer Mode: could not tell (the firmware did not report it).")
    else:
        dev_mode = None
        message = f"MQTT connection failed. Ensure printer at {shown_ip()} is on and access code is correct."
        logger.error(f"   ❌ {message}")
        log_pin_hint()
        extra = {"certificate_fingerprint": fp} if fp else None
        emit_doctor_failure("mqtt", EXIT_NETWORK_ERROR, message, extra=extra)
        abort("", exit_code=EXIT_NETWORK_ERROR)

    logger.info(f"   [3/4] Verifying FTPS connectivity to {shown_ip()}:990...")
    if ftps_error is None:
        logger.info("   ✅ FTPS connection established.")
        # Reuse the open session to learn the storage layout (no /model/
        # directory means A1-style root storage) so upload failures on a
        # reshuffled firmware are diagnosable in one glance.
        if storage_layout == FTP_ROOT_DIR:
            logger.info("   ℹ️ Root storage layout detected: uploads go to the FTP root instead of /model/.")
    else:
        message = f"FTPS connection failed: {ftps_error}"
        logger.error(f"   ❌ {message}")
        log_pin_hint()
        extra = {"certificate_fingerprint": fp} if fp else None
        emit_doctor_failure("ftps", EXIT_NETWORK_ERROR, message, extra=extra)
        abort("", exit_code=EXIT_NETWORK_ERROR)

    from bambu_cli.interactive.core import slicer_preflight_problem

    logger.info("   [4/4] Checking OrcaSlicer availability...")
    slicer_problem = slicer_preflight_problem(ctx.settings)
    if slicer_problem is None:
        logger.info("   ✅ OrcaSlicer and profiles found.")
    else:
        logger.warning(f"   ⚠️  {slicer_problem}")
        logger.warning("      Pre-sliced .gcode and .gcode.3mf files still print without OrcaSlicer.")

    if fp and not simulation:
        pinned = _expected_fingerprint()
        if pinned == fp:
            # Already pinned and matching: the hex adds nothing and is the value
            # that leaked into the committed demo GIFs. Show it only with -v.
            if verbose:
                logger.info(f"   🔐 Printer certificate SHA-256: {fp}")
            logger.info("   🔐 ✅ Printer certificate matches the pinned cert_fingerprint in your config.")
        elif pinned:
            logger.warning("   🔐 ⚠️  Printer certificate does NOT match the cert_fingerprint in your config!")
            logger.warning(f"      Seen: {fp[:8]}…  (re-run with -v to print the full SHA-256)")
        else:
            # Not pinned yet: the user needs the full value to pin it.
            logger.info(f"   🔐 Printer certificate SHA-256: {fp}")
            active_printer = ctx.printer_name or requested_printer
            if ctx.settings.insecure_tls or not _offer_pin_fingerprint(
                fp, getattr(ctx, "config_path", None) or CONFIG_PATH, json_mode, printer_name=active_printer
            ):
                logger.info('      Add "cert_fingerprint": "<above>" to config.json to pin this connection.')

    configured = resolve_model(ctx.settings.printer_model)
    firmware = status.get("sw_ver")
    if modules:
        first_mod = modules[0] if isinstance(modules[0], dict) else {}
        ota = next((m for m in modules if isinstance(m, dict) and m.get("name") == "ota"), None) or first_mod
        firmware = ota.get("sw_ver") or firmware
    reported = _reported_model(modules)
    if not simulation and not ctx.settings.printer_model:
        active_printer = getattr(ctx, "printer_name", None) or requested_printer
        printer_flag = f" --printer {display_safe(active_printer)}" if active_printer else ""
        suggested = reported.key if reported is not None else "<MODEL>"
        logger.warning(
            "   ⚠️  The printer model is not set, so slicing and starting prints are refused: "
            f"run plate setup{printer_flag} --model {suggested}"
        )
    elif reported is not None and (configured is None or reported.key != configured.key):
        active_printer = getattr(ctx, "printer_name", None) or requested_printer
        printer_flag = f" --printer {display_safe(active_printer)}" if active_printer else ""
        logger.warning(
            f"   ⚠️  config.json says {ctx.settings.printer_model} but the printer reports "
            f"{reported.full_name}: run plate setup{printer_flag} --model {reported.key}"
        )

    if simulation:
        camera_snapshot = False
        camera_snapshot_note = "Simulation mode has no camera: camera snapshots are unavailable under --sim."
    else:
        camera_snapshot = bool(configured and configured.direct_camera)
        camera_snapshot_note = _camera_note(
            configured,
            direct_only=bool(ctx.settings.camera_direct_only),
            allow_streamer=bool(ctx.settings.camera_allow_streamer),
        )

    capabilities = _json_display_paths(
        {
            "model": status.get("hw_ver") or (configured.full_name if configured else ctx.settings.printer_model),
            "firmware": firmware or "Unknown",
            "serial": _redacted_serial(),
            "capabilities": {
                "ams": "ams" in status,
                "chamber_light": _chamber_light_reported(status),
                "camera_snapshot": camera_snapshot,
                "camera_snapshot_note": camera_snapshot_note,
            },
        }
    )

    if cap_path:
        try:
            with open(cap_path, "w", encoding="utf-8") as f:
                json.dump(capabilities, f, indent=2, allow_nan=False)
        except OSError as e:
            message = (
                f"Could not write printer capabilities to {_path_for_message(cap_path)}: {_exception_for_message(e)}"
            )
            logger.error(message)
            emit_doctor_failure("output", EXIT_FILE_ERROR, message, extra={"output": cap_path})
            abort("", exit_code=EXIT_FILE_ERROR)
    logger.info(
        f"\n✨ Printer Details: Model={display_safe(capabilities['model'])}, "
        f"Firmware={display_safe(capabilities['firmware'])}, Serial={capabilities['serial']}"
    )
    saved = f" Printer capabilities saved to {_display_path(cap_path)}" if cap_path else ""
    if slicer_problem is None:
        logger.info(f"✅ All checks passed!{saved}")
    else:
        logger.warning(f"⚠️  Printer checks passed, but slicing requires OrcaSlicer.{saved}")
    if json_mode:
        # Mask IP address inside doctor capabilities report unless --verbose is checked (A0530-SEC-16)
        reported_ip = ctx.settings.printer_ip if verbose else "<redacted>"
        from bambu_cli.contracts import Doctor

        emit_json(
            Doctor(
                status="ok",
                command="doctor",
                certificate_fingerprint=fp,
                printer_reachable=True,
                developer_mode=dev_mode,
                reported_model=reported.key if reported else None,
                slicer_ready=slicer_problem is None,
                slicer_warning=slicer_problem,
            ).to_payload(
                ok=True,
                output=cap_path,
                printer_ip=reported_ip,
                capabilities=capabilities,
            )
        )
