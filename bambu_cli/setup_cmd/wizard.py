"""The `setup` command: guided/non-interactive config creation and mDNS discovery."""

import ipaddress
import os
import re
import socket
import sys
import threading
from typing import Any

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.argutils import setup_args_provided as _setup_args_provided
from bambu_cli.config import MODEL_MAPPING, _access_code_value_problem, get_network_timeout, resolve_access_code_path
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.errors import ConfigError, abort
from bambu_cli.logging_utils import logger
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.setup_cmd.common import (
    FINGERPRINT_CAPTURE_TIMEOUT_S,
    _build_setup_config,
    _config_path,
    _looks_like_placeholder,
    _normalize_model,
    _normalize_nozzle,
    _prompt_access_code_file_path,
    _prompt_secret,
    _prompt_text,
    _prompt_validated,
    _setup_file_error,
    _setup_json_error,
    _setup_path_details,
    _setup_summary,
    _validate_setup_access_code_file,
    _write_setup_config,
    announce_fingerprint,
    capture_cert_fingerprint,
)
from bambu_cli.textsafe import display_safe
from bambu_cli.tlspin import normalize_fingerprint
from bambu_cli.utils import emit_json

_IP_PLACEHOLDERS = {"0.0.0.0", "192.168.0.XXX", "PRINTER_IP", "USER_PROVIDED_IP"}
_SERIAL_PLACEHOLDERS = {"UNKNOWN", "YOUR_SERIAL", "YOUR_PRINTER_SERIAL", "USER_PROVIDED_SERIAL", "<REDACTED>"}
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")


def _service_info_address(info):
    """Extract the first usable IP address from zeroconf service info."""
    parsed_addresses = getattr(info, "parsed_addresses", None)
    if callable(parsed_addresses):
        try:
            addresses = list(parsed_addresses())
        except (TypeError, ValueError, OverflowError):
            addresses = []
        if addresses:
            return addresses[0]

    for raw in getattr(info, "addresses", []) or []:
        try:
            if len(raw) == 4:
                return socket.inet_ntoa(raw)
            if len(raw) == 16:
                return socket.inet_ntop(socket.AF_INET6, raw)
        except (OSError, ValueError):
            continue

    raise ValueError("service did not advertise a usable IP address")


def _discovered_address_problem(ip):
    """``(usable, why)`` for an address a printer on this network would not have, or None.

    mDNS is unauthenticated: anything on the LAN can answer, and the access
    code is sent to whatever address is configured. An address no printer can
    have (unspecified, multicast) is unusable; one a printer here would not
    have (this computer, the public internet) needs the user's explicit yes.
    """
    try:
        addr = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return False, f"{display_safe(str(ip))} is not an IP address"
    if addr.is_unspecified or addr.is_multicast:
        return False, f"{ip} cannot be a printer's address"
    if addr.is_loopback:
        return True, f"{ip} is this computer, not a printer"
    if addr.is_private or addr.is_link_local:
        return None
    return True, f"{ip} is not a local network address"


def _choose_discovered(args, discovered):
    """The discovered printer the user confirms, or None to enter one by hand.

    A lone result is shown and confirmed rather than taken: on a network with
    a spoofed answer it is the only thing between the access code and a
    stranger. Choosing one of several by number is the confirmation, unless
    its address is flagged.
    """
    several = len(discovered) > 1
    logger.info("\nSelect a printer:" if several else "\nFound one printer:")
    for i, d in enumerate(discovered):
        prefix = f"  [{i}] " if several else "  "
        logger.info(f"{prefix}{display_safe(d['name'])} ({d['ip']})")
        flagged = _discovered_address_problem(d["ip"])
        if flagged:
            logger.warning(f"      ⚠️  {flagged[1]}")
    if several:

        def _validate_choice(choice):
            try:
                idx = int(choice)
            except ValueError:
                raise ValueError(
                    f"Invalid input: '{display_safe(choice)}'. Enter a number between 0 and {len(discovered) - 1}."
                ) from None
            if idx < 0 or idx >= len(discovered):
                raise ValueError(f"Invalid selection: '{display_safe(choice)}'. Must be 0-{len(discovered) - 1}.")
            return idx

        idx = _prompt_validated(
            "Choice: ",
            _validate_choice,
            args,
            max_attempts=3,
            exit_code=EXIT_COMMAND_ERROR,
            exhausted_message="No valid printer selection entered after 3 attempts.",
            prompt_fn=_prompt_text,
            log=logger,
        )
        selected = discovered[idx]
    else:
        selected = discovered[0]
    flagged = _discovered_address_problem(selected["ip"])
    if flagged:
        answer = _prompt_text(f"{flagged[1]}. Use it anyway? [y/N]: ", args).strip().lower()
        return selected if answer in ("y", "yes") else None
    if several:
        return selected
    answer = _prompt_text("Use this printer? [Y/n]: ", args).strip().lower()
    return selected if answer in ("", "y", "yes") else None


def _parse_mdns_printer_identity(name):
    """Return (serial, model) from a Bambu mDNS service name.

    ``model`` is None when the name does not carry one: the setup prompt then
    asks instead of pre-filling a guess.
    """
    match = re.search(r"BBLP-([^._]+)", name, re.IGNORECASE)
    service_id = match.group(1).upper() if match else ""
    detected_model = None
    serial = service_id or "YOUR_SERIAL"

    mdns_model_tokens: dict[str, str] = {model: model for model in MODEL_MAPPING}
    mdns_model_tokens["H2DP"] = "H2DPRO"
    mdns_model_tokens["H2D-PRO"] = "H2DPRO"

    for token in sorted(mdns_model_tokens, key=len, reverse=True):
        prefix = f"{token}-"
        if service_id == token:
            detected_model = mdns_model_tokens[token]
            serial = "YOUR_SERIAL"
            break
        if service_id.startswith(prefix):
            detected_model = mdns_model_tokens[token]
            serial = service_id[len(prefix) :] or "YOUR_SERIAL"
            break

    return serial, detected_model


def _parse_ip_literal(val):
    """Parse an IPv4/IPv6 literal (with optional zone ID or IPv6 brackets).

    Returns ``(ip_obj, normalized_str)`` or raises ``ValueError``.
    """
    candidate = val
    bracketed = candidate.startswith("[") and candidate.endswith("]")
    if bracketed:
        candidate = candidate[1:-1]
    if "%" in candidate:
        ip_part, zone = candidate.split("%", 1)
        if not zone:
            raise ValueError("empty IPv6 zone")
    else:
        ip_part = candidate
    addr = ipaddress.ip_address(ip_part)
    if bracketed and addr.version != 6:
        raise ValueError("brackets are only valid for IPv6 addresses")
    if "%" in candidate and addr.version != 6:
        raise ValueError("zone IDs are only valid for IPv6 addresses")
    return addr, candidate


def _validate_printer_ip(raw):
    """Validate a manually entered printer IP address immediately at prompt time."""
    val = str(raw or "").strip()
    if not val:
        raise ValueError("IP address is required. Enter a valid IPv4 or IPv6 address (e.g. 192.168.1.50).")
    if _looks_like_placeholder(val, _IP_PLACEHOLDERS):
        raise ValueError(
            f"'{display_safe(val)}' is a placeholder, not a printer IP address. "
            "Enter your printer's real IP (e.g. 192.168.1.50)."
        )
    try:
        addr, normalized = _parse_ip_literal(val)
    except ValueError:
        raise ValueError(
            f"Invalid IP address: '{display_safe(val)}'. Enter a valid IPv4 or IPv6 address (e.g. 192.168.1.50)."
        ) from None
    if addr.is_unspecified or addr.is_multicast:
        raise ValueError(f"'{display_safe(val)}' cannot be a printer's IP address. Enter your printer's LAN IP.")
    return normalized


def _is_valid_printer_hostname(val):
    """Return True for a dotted LAN/mDNS hostname (e.g. ``printer.local`` or ``printer.lan``)."""
    if not val:
        return False
    host = val[:-1] if val.endswith(".") else val
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    if len(labels) < 2:
        return False
    if not all(_DNS_LABEL_RE.match(label) for label in labels):
        return False
    tld = labels[-1]
    return not tld.isdigit() and any(ch.isascii() and ch.isalpha() for ch in tld)


def _validate_printer_address(raw):
    """Validate a non-interactive ``--printer-ip``: IPv4/IPv6 address or dotted LAN/mDNS hostname."""
    val = str(raw or "").strip()
    if not val:
        raise ValueError("IP address or hostname is required (e.g. 192.168.1.50 or printer.local).")
    if _looks_like_placeholder(val, _IP_PLACEHOLDERS):
        raise ValueError(
            f"'{display_safe(val)}' is a placeholder, not a printer address. "
            "Enter your printer's real IP or hostname (e.g. 192.168.1.50 or printer.local)."
        )
    try:
        addr, normalized = _parse_ip_literal(val)
    except ValueError:
        if _is_valid_printer_hostname(val):
            return val
        raise ValueError(
            f"Invalid printer IP or hostname: '{display_safe(val)}'. "
            "Enter a valid IPv4/IPv6 address or LAN hostname (e.g. 192.168.1.50 or printer.local)."
        ) from None
    if addr.is_unspecified or addr.is_multicast:
        raise ValueError(f"'{display_safe(val)}' cannot be a printer's IP address. Enter your printer's LAN IP.")
    return normalized


def _validate_printer_serial(raw):
    """Validate a manually entered printer serial number immediately at prompt time."""
    serial_val = str(raw or "").strip().upper()
    if not serial_val:
        raise ValueError("Serial number is required. Enter the serial from the printer sticker or info screen.")
    if _looks_like_placeholder(serial_val, _SERIAL_PLACEHOLDERS):
        raise ValueError(
            f"'{display_safe(serial_val)}' is a placeholder, not a real serial number. "
            "Enter the serial from the printer sticker or info screen."
        )
    if not re.match(r"^[A-Za-z0-9_-]+$", serial_val):
        raise ValueError(
            f"Invalid serial number: '{display_safe(serial_val)}'. Use only letters, digits, hyphens, and underscores."
        )
    return serial_val


def _prompt_printer_model(args, detected_model, *, default_model=None):
    """Ask for the printer model until the answer is a supported one.

    There is no silent default. A detected or saved model is offered as the
    default answer; with nothing known the user has to type one.
    """
    if detected_model:
        logger.info(f"Printer model detected: {detected_model}")
    effective_default = detected_model or default_model
    return _prompt_validated(
        f"Printer model ({'/'.join(MODEL_MAPPING)}): ",
        lambda answer: _normalize_model(answer, effective_default),
        args,
        default=effective_default,
        max_attempts=3,
        exit_code=EXIT_CONFIG_ERROR,
        exhausted_message="No supported printer model entered; setup was not saved.",
        prompt_fn=_prompt_text,
        log=logger,
    )


_ORIG_CONFIG_PATH = _config_path


def _existing_setup_config():
    """The current config.json as a dict, or {} when absent or not a JSON object.

    One that exists but cannot be opened stops setup (see ``_require_readable_config``).
    """
    from bambu_cli.config import read_config_json
    from bambu_cli.setup_cmd import common as _common

    path = _config_path() if _config_path is not _ORIG_CONFIG_PATH else _common._config_path()
    _common._require_readable_config(path)
    try:
        data = read_config_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _same_path(first, second):
    """True when two ``access_code_file`` values name the same file (relative ones sit next to config.json)."""
    if not (first and second):
        return False
    from bambu_cli.config import resolve_access_code_path

    path = _config_path()
    return os.path.abspath(resolve_access_code_path(first, path)) == os.path.abspath(
        resolve_access_code_path(second, path)
    )


def _warn_if_slicer_missing(orca_slicer, profiles_dir, printer_model=None):
    """Warn when OrcaSlicer or its profiles were not found on disk."""
    from bambu_cli.config import orca_install_hint
    from bambu_cli.printer_models import capabilities_for_model

    capabilities = capabilities_for_model(printer_model)
    if not capabilities.can_slice:
        logger.info(
            f"ℹ️  {capabilities.slice_refusal} "
            "OrcaSlicer is not required; upload, status, and snapshot commands are ready."
        )
        return
    if orca_slicer and profiles_dir:
        return
    if not orca_slicer and not profiles_dir:
        missing = "OrcaSlicer and its BBL profiles were not found on this machine."
    elif not orca_slicer:
        missing = "OrcaSlicer was not found on this machine."
    else:
        missing = "OrcaSlicer BBL profiles were not found on this machine."
    logger.warning(f"⚠️  {missing} {orca_install_hint()}")
    logger.warning("   Pre-sliced .gcode and .gcode.3mf files still print without OrcaSlicer.")


def _resolve_existing_profile(existing, printer_name=None):
    """Resolve the target ``(printer_name, profile_dict)`` from an existing config dict."""
    from bambu_cli.config import is_multi_printer_config

    existing_profile = {}
    resolved_name = printer_name
    if is_multi_printer_config(existing):
        raw_printers = existing.get("printers")
        printers: dict = raw_printers if isinstance(raw_printers, dict) else {}
        if resolved_name is None:
            default_name = existing.get("default_printer")
            if isinstance(default_name, str) and default_name in printers:
                resolved_name = default_name
            elif len(printers) == 1:
                resolved_name = next(iter(printers))
        if resolved_name and isinstance(printers.get(resolved_name), dict):
            existing_profile = printers[resolved_name]
    elif resolved_name is None or resolved_name == "default":
        existing_profile = existing
    for key, alias in (("model", "printer_model"), ("nozzle", "nozzle_size")):  # documented aliases
        if existing_profile.get(key) is None and existing_profile.get(alias) is not None:
            existing_profile = {**existing_profile, key: existing_profile[alias]}
    return resolved_name, existing_profile


def _load_existing_access_code(profile):
    """Return the existing valid access code for ``profile`` without logging it, or None."""
    if not isinstance(profile, dict):
        return None
    configured_file = profile.get("access_code_file")
    if isinstance(configured_file, str) and configured_file.strip():
        from bambu_cli.config import resolve_access_code_path

        expanded = resolve_access_code_path(configured_file, _config_path())
        try:
            with open(expanded, encoding="utf-8-sig") as f:
                candidate = f.read().strip()
        except OSError:
            candidate = ""
        if candidate and not _access_code_value_problem(candidate):
            return candidate
    inline_code = profile.get("access_code")
    if isinstance(inline_code, str):
        candidate = inline_code.strip()
        if candidate and not _access_code_value_problem(candidate):
            return candidate
    return None


def _cmd_setup_noninteractive(args):
    from bambu_cli.config import (
        detect_orca_slicer,
        detect_profiles_dir,
        resolve_requested_printer,
        validate_profile_name,
    )
    from bambu_cli.setup_cmd.common import _default_access_code_file_path

    raw_printer = resolve_requested_printer(args)
    printer_name = None
    if raw_printer is not None:
        try:
            printer_name = validate_profile_name(raw_printer)
        except ValueError as exc:
            _setup_json_error(args, str(exc))

    ip = _namespace_get(args, "printer_ip")
    ip_supplied = bool(ip)
    serial = _namespace_get(args, "serial")
    access_code = _namespace_get(args, "access_code")
    access_code_env = _namespace_get(args, "access_code_env")
    access_code_file = _namespace_get(args, "access_code_file")
    expanded_access_code_file = _validate_setup_access_code_file(args, access_code_file)

    if access_code and access_code_env:
        _setup_json_error(args, "Use only one of --access-code or --access-code-env.")
    if access_code_env:
        access_code = os.environ.get(access_code_env)
        if not access_code:
            message = f"Environment variable {access_code_env} is not set or empty."
            _setup_json_error(args, message, access_code_env=access_code_env)

    # Update mode: with a config already present, values not given on the
    # command line are kept, so `plate setup --printer-ip <new-ip>` or
    # `--access-code-env CODE` changes just that (as the docs describe). The
    # printer-specific values -- address, model, nozzle, access code, pin -- are
    # only inherited for the same printer (serial unchanged); a pin or code from
    # another printer would fail closed or authenticate against the wrong one.
    existing = _existing_setup_config() if _setup_args_provided(args) else {}
    printer_name, existing_profile = _resolve_existing_profile(existing, printer_name)

    same_printer = bool(existing_profile) and (
        not serial or str(serial).strip().upper() == str(existing_profile.get("serial", "")).strip().upper()
    )
    inherited = existing_profile if same_printer else {}
    rotating_configured_file = False
    inherited_inline_code = False
    if same_printer:
        ip = ip or existing_profile.get("printer_ip")
        serial = serial or existing_profile.get("serial")
        raw_configured_file = existing_profile.get("access_code_file")
        configured_file = (
            raw_configured_file.strip()
            if isinstance(raw_configured_file, str) and raw_configured_file.strip()
            else None
        )
        raw_inline_code = existing_profile.get("access_code")
        inline_code = raw_inline_code.strip() if isinstance(raw_inline_code, str) and raw_inline_code.strip() else None
        if not access_code and not access_code_file:
            if configured_file:
                access_code_file = configured_file
            elif inline_code:
                access_code = inline_code
                inherited_inline_code = True
        elif access_code and not access_code_file and configured_file:
            access_code_file = configured_file
        # A new code for the file this printer already uses is a rotation, not a
        # clobber of some unrelated secret.
        rotating_configured_file = bool(access_code and _same_path(access_code_file, configured_file))
        expanded_access_code_file = _validate_setup_access_code_file(args, access_code_file)

    # An access code given without --access-code-file goes into a 0600 secret file
    # next to config.json, never inline. (One inherited from an inline config is
    # left as it is; `setup --migrate-access-code` moves it.) A named profile gets its own file so
    # sibling profiles never overwrite each other's credentials.
    stored_in_new_file = False
    if access_code and not access_code_file and not inherited_inline_code:
        access_code_file = _default_access_code_file_path(printer_name=printer_name)
        expanded_access_code_file = _validate_setup_access_code_file(args, access_code_file)
        stored_in_new_file = True

    model_value = _namespace_get(args, "model") or inherited.get("model")

    missing = []
    if not ip:
        missing.append("--printer-ip")
    if not serial:
        missing.append("--serial")
    if not access_code and not access_code_file:
        missing.append("--access-code, --access-code-env, or --access-code-file")
    if not model_value:
        # No default: the model picks the machine profile, and a guessed one
        # slices G-code for another printer's bed.
        missing.append("--model")
    if missing:
        message = "Non-interactive setup is missing required values: " + ", ".join(missing)
        _setup_json_error(args, message, missing=missing)

    if expanded_access_code_file and not access_code:
        from bambu_cli.config import access_code_cwd_hint

        cwd_hint = access_code_cwd_hint(access_code_file, _config_path())
        if cwd_hint:
            _setup_json_error(args, cwd_hint, **_setup_path_details(access_code_file=expanded_access_code_file))
        if not os.path.exists(expanded_access_code_file):
            message = f"Access code file not found: {_display_path(expanded_access_code_file)}"
            _setup_json_error(args, message, **_setup_path_details(access_code_file=expanded_access_code_file))
        try:
            with open(expanded_access_code_file, encoding="utf-8-sig") as f:
                access_code_problem = _access_code_value_problem(f.read().strip())
        except OSError as exc:
            reason = getattr(exc, "strerror", None) or str(exc)
            message = f"Access code file could not be read: {reason}"
            _setup_json_error(args, message, **_setup_path_details(access_code_file=expanded_access_code_file))
        if access_code_problem:
            _setup_json_error(
                args, access_code_problem, **_setup_path_details(access_code_file=expanded_access_code_file)
            )

    placeholder_errors = []
    if _looks_like_placeholder(ip, _IP_PLACEHOLDERS):
        placeholder_errors.append("--printer-ip")
    if _looks_like_placeholder(serial, _SERIAL_PLACEHOLDERS):
        placeholder_errors.append("--serial")
    if access_code and _looks_like_placeholder(
        access_code, {"ACCESS_CODE", "YOUR_ACCESS_CODE", "USER_PROVIDED_ACCESS_CODE"}
    ):
        placeholder_errors.append("--access-code/--access-code-env")
    if placeholder_errors:
        message = (
            "Non-interactive setup received placeholder values for: "
            + ", ".join(placeholder_errors)
            + ". Replace placeholders with real printer details before running setup."
        )
        _setup_json_error(args, message, placeholders=placeholder_errors)

    if ip_supplied:
        try:
            ip = _validate_printer_address(ip)
        except ValueError as exc:
            _setup_json_error(args, str(exc))

    orca_slicer = _namespace_get(args, "orca_slicer") or existing.get("orca_slicer") or detect_orca_slicer()
    profiles_dir = _namespace_get(args, "profiles_dir") or existing.get("profiles_dir") or detect_profiles_dir()
    try:
        config = _build_setup_config(
            ip=ip,
            serial=serial,
            model=_normalize_model(model_value),
            nozzle=_normalize_nozzle(_namespace_get(args, "nozzle") or inherited.get("nozzle")),
            access_code=access_code,
            access_code_file=access_code_file,
            # Local install paths belong to this machine, not the printer.
            orca_slicer=orca_slicer,
            profiles_dir=profiles_dir,
            cert_fingerprint=_namespace_get(args, "cert_fingerprint") or inherited.get("cert_fingerprint"),
            insecure_tls=bool(_namespace_get(args, "insecure_tls", False)) or inherited.get("insecure_tls") is True,
        )
    except ValueError as exc:
        _setup_json_error(args, str(exc))
    fingerprint_info = _settle_noninteractive_fingerprint(args, config, inherited, ip)
    # Refuse to silently clobber an existing secret file when both --access-code
    # and --access-code-file are given (the existence check above is skipped in
    # that case). Fails closed on an unreadable existing file too.
    if access_code and access_code_file and not rotating_configured_file and not _namespace_get(args, "force", False):
        conflict = _access_code_file_overwrite_conflict(expanded_access_code_file, access_code)
        if conflict:
            message = f"{conflict} (pass --force to overwrite, or point --access-code-file at a new path)."
            _setup_json_error(args, message, **_setup_path_details(access_code_file=expanded_access_code_file))
    try:
        written = _write_setup_config(
            config,
            access_code_file_secret=access_code if access_code_file else None,
            printer_name=printer_name,
        )
    except OSError as exc:
        reason = getattr(exc, "strerror", None) or str(exc)
        message = f"Could not write setup files: {reason}"
        _setup_file_error(
            args,
            message,
            **_setup_path_details(config_path=_config_path(), access_code_file=expanded_access_code_file),
        )
    if stored_in_new_file:
        logger.info(
            f"   Stored the access code in {_display_path(expanded_access_code_file)} (mode 0600), not in config.json."
        )
    _warn_if_slicer_missing(orca_slicer, profiles_dir, printer_model=config.get("model"))
    if _namespace_get(args, "json", False):
        emit_json(_setup_summary(config, printer_name=printer_name, written=written, fingerprint=fingerprint_info))


def _settle_noninteractive_fingerprint(args, config, inherited, ip):
    """Decide the certificate pin for a non-interactive setup and show it.

    An explicit ``--cert-fingerprint``, a pin kept for the same printer, and an
    explicit ``--insecure-tls`` are never overwritten and need no connection.
    Otherwise the printer's certificate is read once with a short timeout and
    pinned on first use. A printer that cannot be reached does not fail setup:
    it finishes with a warning that no pin was stored.
    """
    info: dict[str, Any] = {"fingerprint": None, "source": None, "warnings": []}
    existing_pin = config.get("cert_fingerprint")
    if existing_pin:
        given = bool(_namespace_get(args, "cert_fingerprint"))
        info["fingerprint"] = existing_pin
        info["source"] = "given" if given else "kept"
        announce_fingerprint(existing_pin, captured=False, log=logger)
        return info
    if config.get("insecure_tls"):
        return info
    timeout = min(float(get_network_timeout(args) or FINGERPRINT_CAPTURE_TIMEOUT_S), FINGERPRINT_CAPTURE_TIMEOUT_S)
    try:
        captured = capture_cert_fingerprint(ip, 8883, timeout=timeout)
        captured = normalize_fingerprint(captured) if captured else None
    except Exception as exc:  # noqa: BLE001 -- an unreachable printer must not fail setup
        captured = None
        reason = _exception_for_message(exc)
    else:
        reason = "no certificate was returned"
    if captured:
        config["cert_fingerprint"] = captured
        info["fingerprint"] = captured
        info["source"] = "captured"
        announce_fingerprint(captured, captured=True, log=logger)
        return info
    warning = (
        f"No certificate pin was stored: could not read the printer's certificate at {display_safe(str(ip))} "
        f"({reason}). Connections are not pinned. Run plate setup again when the printer is reachable, "
        "or pass --cert-fingerprint."
    )
    logger.warning(f"⚠️  {warning}")
    info["warnings"].append(warning)
    return info


def _access_code_file_overwrite_conflict(expanded_access_code_file, new_code):
    """Return a reason string if writing ``new_code`` would clobber an existing
    secret file, else None.

    Secret-file writes are backup=False, so an existing credential (possibly
    shared with another printer profile or script) would be unrecoverable.
    Fails **closed**: an existing file whose contents cannot be read is treated
    as a conflict too — we must not overwrite what we cannot confirm is identical.
    """
    if not os.path.exists(expanded_access_code_file):
        return None
    try:
        with open(expanded_access_code_file, encoding="utf-8-sig") as f:
            existing_secret = f.read().strip()
    except OSError:
        return (
            f"Access code file already exists and could not be read: "
            f"{_display_path(expanded_access_code_file)}. Refusing to overwrite it."
        )
    if existing_secret != (new_code or "").strip():
        return (
            f"Access code file already exists with different contents: "
            f"{_display_path(expanded_access_code_file)}. Refusing to overwrite it."
        )
    return None


def _confirm_interactive_access_code_file_overwrite(args, expanded_access_code_file, new_code):
    """Interactive guard: refuse to silently clobber a differing/unreadable
    existing secret file. Prompts for explicit confirmation, defaulting to NO.

    The interactive wizard's default target is a fixed path, so re-running it can
    land on a secret file shared with another printer profile. Mirrors the
    non-interactive --force gate with a confirmation prompt instead of a flag.
    """
    conflict = _access_code_file_overwrite_conflict(expanded_access_code_file, new_code)
    if not conflict:
        return
    logger.warning(f"⚠️  {conflict}")
    choice = _prompt_text("Overwrite the existing access code file? [y/N]: ", args).lower()
    if choice not in ("y", "yes"):
        logger.error("Aborted to avoid overwriting the existing access code file.")
        abort("", exit_code=EXIT_CONFIG_ERROR)


def _prompt_interactive_access_code(args, max_attempts=3, *, existing_access_code=None):
    """Prompt for the access code, rejecting empty/placeholder input.

    When ``existing_access_code`` is a valid saved credential (during re-run),
    pressing Enter keeps it without printing or logging the secret value.
    """
    has_existing = bool(existing_access_code and not _access_code_value_problem(existing_access_code))
    prompt = (
        "Enter Access Code (leave blank to keep existing): "
        if has_existing
        else "Enter Access Code (found on printer screen): "
    )
    for attempt in range(max_attempts):
        access_code = _prompt_secret(prompt, args).strip()
        if not access_code and has_existing:
            return existing_access_code
        problem = _access_code_value_problem(access_code)
        if not problem:
            return access_code
        logger.error(problem)
        remaining = max_attempts - attempt - 1
        if remaining > 0:
            logger.info(f"   Please try again ({remaining} {'attempt' if remaining == 1 else 'attempts'} remaining).")
    logger.error("No valid access code provided after multiple attempts.")
    abort("", exit_code=EXIT_CONFIG_ERROR)


def _cmd_setup_interactive(args):
    """TTY-only guided setup (mDNS + prompts). Unit-tested via headless rejection + noninteractive."""
    from bambu_cli.config import (
        detect_orca_slicer,
        detect_profiles_dir,
        resolve_requested_printer,
        validate_profile_name,
    )

    raw_printer = resolve_requested_printer(args)
    printer_name = None
    if raw_printer is not None:
        try:
            printer_name = validate_profile_name(raw_printer)
        except ValueError as exc:
            logger.error(str(exc))
            abort("", exit_code=EXIT_CONFIG_ERROR)
    explicit_printer_name = printer_name

    existing = _existing_setup_config()
    resolved_printer_name, existing_profile = _resolve_existing_profile(existing, printer_name)

    discovered = []
    use_manual = bool(_namespace_get(args, "manual", False))

    if not use_manual:
        try:
            from zeroconf import ServiceBrowser, Zeroconf
        except ImportError:
            logger.warning("⚠️  'zeroconf' package is not installed; network printer auto-discovery is disabled.")
            logger.info(
                "   To enable auto-discovery, reinstall the package "
                "(e.g. `uv pip install -e .` from a source checkout, or `pip install platecli`)."
            )
            choice = _prompt_text("Would you like to perform a manual configuration instead? [Y/n]: ", args).lower()
            if choice in ("", "y", "yes"):
                use_manual = True
            else:
                abort("", exit_code=EXIT_CONFIG_ERROR)

    if not use_manual:
        logger.info("🔍 Scanning local network for Bambu printers...")
        seen_services = set()
        discovery_lock = threading.Lock()
        discovery_event = threading.Event()

        class MyListener:
            def add_service(self, zc, type_, name):
                try:
                    info = zc.get_service_info(type_, name)
                except Exception as exc:
                    logger.debug(f"Ignoring mDNS service {display_safe(name)}: {exc}")
                    return
                if info:
                    # Bambu printers usually advertise as _bblp._tcp.local
                    try:
                        ip = _service_info_address(info)
                    except ValueError as e:
                        logger.warning(f"⚠️  Skipping {display_safe(name)}: {e}")
                        return
                    unusable = _discovered_address_problem(ip)
                    if unusable and not unusable[0]:
                        logger.warning(f"⚠️  Skipping {display_safe(name)}: {unusable[1]}")
                        return
                    service_key = (name, ip)
                    with discovery_lock:
                        if service_key in seen_services:
                            logger.debug(f"Ignoring duplicate mDNS service: {display_safe(name)} at {ip}")
                            return
                        seen_services.add(service_key)
                        discovered.append({"name": name, "ip": ip, "info": info})
                    logger.info(f"   ✨ Found: {display_safe(name)} at {ip}")

            def update_service(self, zc, type_, name):
                pass

            def remove_service(self, zc, type_, name):
                pass

        zc = None
        browser = None
        # argparse (positive_seconds) already validated --scan-timeout.
        scan_timeout = 5.0
        if getattr(args, "scan_timeout", None) is not None:
            scan_timeout = float(args.scan_timeout)
        try:
            zc = Zeroconf()
            browser = ServiceBrowser(zc, "_bblp._tcp.local.", MyListener())
            discovery_event.wait(timeout=scan_timeout)
        except Exception as e:
            logger.warning(f"⚠️   mDNS discovery error: {e}. Falling back to manual configuration...")
            use_manual = True
        finally:
            if browser is not None:
                try:
                    browser.cancel()
                except Exception:
                    pass
            if zc is not None:
                try:
                    zc.close()
                except Exception:
                    pass

    selected = None
    if not use_manual:
        if not discovered:
            logger.warning(
                "⚠️  No printers found via mDNS. VLANs, VPNs, and firewalls can block local network discovery."
            )
            choice = _prompt_text("Would you like to perform a manual configuration instead? [Y/n]: ", args).lower()
            if choice in ("", "y", "yes"):
                use_manual = True
            else:
                abort("", exit_code=EXIT_NETWORK_ERROR)
        else:
            selected = _choose_discovered(args, discovered)
            use_manual = selected is None

    if selected is None:
        default_ip = None
        if isinstance(existing_profile.get("printer_ip"), str):
            try:
                default_ip = _validate_printer_ip(existing_profile["printer_ip"])
            except ValueError:
                default_ip = None
        ip = _prompt_validated(
            "Enter Printer IP Address (e.g. 192.168.1.50): ",
            _validate_printer_ip,
            args,
            default=default_ip,
            max_attempts=3,
            exit_code=EXIT_CONFIG_ERROR,
            exhausted_message="No valid printer IP address entered; setup was not saved.",
            prompt_fn=_prompt_text,
            log=logger,
        )
        default_serial = None
        if isinstance(existing_profile.get("serial"), str):
            try:
                default_serial = _validate_printer_serial(existing_profile["serial"])
            except ValueError:
                default_serial = None
        serial = _prompt_validated(
            "Enter Printer Serial Number (sticker or info screen): ",
            _validate_printer_serial,
            args,
            default=default_serial,
            max_attempts=3,
            exit_code=EXIT_CONFIG_ERROR,
            exhausted_message="No valid printer serial number entered; setup was not saved.",
            prompt_fn=_prompt_text,
            log=logger,
        )
        detected_model = None
        logger.info("\nConfiguring manual printer...")
    else:
        ip = selected["ip"]
        # Extract serial/model from names like
        # "BBLP-P1P-SN123._bblp._tcp.local." without saving "P1P-SN123"
        # as the MQTT serial.
        serial, detected_model = _parse_mdns_printer_identity(selected["name"])

        logger.warning(
            f"⚠️  Printer discovered via unauthenticated mDNS. Verify that the reported IP "
            f"({selected['ip']}) belongs to your actual printer to protect your access code!"
        )
        logger.info(f"\nConfiguring {display_safe(selected['name'])}...")
        try:
            serial = _validate_printer_serial(serial)
        except ValueError:
            logger.warning(
                f"⚠️  Could not determine a valid printer serial from mDNS name {display_safe(selected['name'])}."
            )
            serial = _prompt_validated(
                "Enter Printer Serial Number (sticker or info screen): ",
                _validate_printer_serial,
                args,
                max_attempts=3,
                exit_code=EXIT_CONFIG_ERROR,
                exhausted_message="No valid printer serial number entered; setup was not saved.",
                prompt_fn=_prompt_text,
                log=logger,
            )

    same_printer = bool(existing_profile) and (
        str(serial).strip().upper() == str(existing_profile.get("serial", "")).strip().upper()
    )
    inherited = existing_profile if same_printer else {}

    existing_access_code = _load_existing_access_code(inherited) if same_printer else None
    access_code = _prompt_interactive_access_code(args, existing_access_code=existing_access_code)

    # Guided prompt for model & nozzle
    existing_model = inherited.get("model") if isinstance(inherited.get("model"), str) else None
    model_input = _prompt_printer_model(args, detected_model, default_model=existing_model)
    raw_existing_nozzle = str(inherited.get("nozzle")).strip() if inherited.get("nozzle") is not None else ""
    default_nozzle = raw_existing_nozzle if raw_existing_nozzle in ("0.2", "0.4", "0.6", "0.8") else "0.4"
    nozzle_input = _prompt_validated(
        "Enter nozzle size (0.2, 0.4, 0.6, 0.8): ",
        lambda answer: _normalize_nozzle(answer, default=default_nozzle, strict=True),
        args,
        default=default_nozzle,
        max_attempts=3,
        exit_code=EXIT_CONFIG_ERROR,
        exhausted_message="No valid nozzle size entered; setup was not saved.",
        prompt_fn=_prompt_text,
        log=logger,
    )
    if explicit_printer_name is None and existing:
        from bambu_cli.config import is_multi_printer_config

        require_profile_name = is_multi_printer_config(existing) and resolved_printer_name is None

        def _validate_optional_profile_name(raw):
            cleaned = str(raw or "").strip()
            if not cleaned:
                if require_profile_name:
                    raise ValueError(
                        "Printer profile name is required when multiple printers exist without a default printer."
                    )
                return None
            return validate_profile_name(cleaned)

        profile_prompt = (
            "Printer profile name (no default printer configured): "
            if require_profile_name
            else "Printer profile name (leave blank to update the default printer): "
        )
        printer_name = _prompt_validated(
            profile_prompt,
            _validate_optional_profile_name,
            args,
            max_attempts=3,
            exit_code=EXIT_CONFIG_ERROR,
            exhausted_message="No valid printer profile name entered; setup was not saved.",
            prompt_fn=_prompt_text,
            log=logger,
        )

    updating_same_profile = same_printer and (printer_name is None or printer_name == resolved_printer_name)
    existing_access_code_file = (
        inherited.get("access_code_file")
        if (updating_same_profile and isinstance(inherited.get("access_code_file"), str))
        else None
    )
    effective_file_profile = printer_name or (resolved_printer_name if updating_same_profile else None)
    access_code_file = _prompt_access_code_file_path(
        args,
        printer_name=effective_file_profile,
        default_path=existing_access_code_file,
        prompt_fn=_prompt_text,
        log=logger,
    )
    _validate_setup_access_code_file(args, access_code_file)
    if access_code_file:
        _confirm_interactive_access_code_file_overwrite(
            args, resolve_access_code_path(access_code_file, _config_path()), access_code
        )

    prev_fingerprint = inherited.get("cert_fingerprint") if isinstance(inherited.get("cert_fingerprint"), str) else None
    try:
        prev_fp_norm = normalize_fingerprint(prev_fingerprint) if prev_fingerprint else None
    except ConfigError:
        prev_fp_norm = None

    fingerprint_info: dict[str, Any] = {"fingerprint": None, "source": None, "warnings": []}
    try:
        logger.info("🔒 Fetching printer TLS certificate fingerprint...")
        # Assumes the printer serves the same certificate on ports 8883 (MQTT),
        # 990 (FTPS), and 6000 (camera) — true for Bambu firmware to date.
        cert_fingerprint = capture_cert_fingerprint(ip, 8883, timeout=get_network_timeout(args))
    except Exception as e:
        logger.warning(f"⚠️  Could not fetch TLS certificate: {e}")
        logger.warning("   Connections may fail if the fingerprint is required.")
        cert_fingerprint = prev_fingerprint
        if cert_fingerprint:
            fingerprint_info.update(fingerprint=cert_fingerprint, source="kept")
            announce_fingerprint(cert_fingerprint, captured=False, log=logger)
        else:
            fingerprint_info["warnings"].append(
                "No certificate pin was stored: the printer's certificate could not be read."
            )
    else:
        new_fp_norm = normalize_fingerprint(cert_fingerprint) if cert_fingerprint else None
        if prev_fp_norm and new_fp_norm and new_fp_norm != prev_fp_norm:
            logger.warning("⚠️  The printer's TLS certificate fingerprint has changed since your previous setup.")
            logger.warning(f"   Previous fingerprint: {prev_fingerprint}")
            logger.warning(f"   New fingerprint:      {cert_fingerprint}")
            logger.warning(
                "   This can happen after a printer firmware update or reset, "
                "or if another device is using this IP address."
            )
            confirm = (
                _prompt_text("Replace the saved TLS certificate fingerprint with the new one? [y/N]: ", args)
                .strip()
                .lower()
            )
            if confirm not in ("y", "yes"):
                logger.error("Aborted without replacing the saved TLS certificate fingerprint.")
                abort("", exit_code=EXIT_CONFIG_ERROR)
        if cert_fingerprint:
            announce_fingerprint(cert_fingerprint, captured=True, log=logger)
            fingerprint_info.update(fingerprint=cert_fingerprint, source="captured")
        else:
            fingerprint_info["warnings"].append("No certificate pin was stored: the printer returned no certificate.")

    orca_slicer = existing.get("orca_slicer") or detect_orca_slicer()
    profiles_dir = existing.get("profiles_dir") or detect_profiles_dir()
    try:
        config = _build_setup_config(
            ip=ip,
            serial=serial,
            model=model_input,
            nozzle=nozzle_input,
            access_code=access_code,
            access_code_file=access_code_file,
            orca_slicer=orca_slicer,
            profiles_dir=profiles_dir,
            cert_fingerprint=cert_fingerprint,
        )
    except ValueError as exc:
        _setup_json_error(args, str(exc))
    try:
        written = _write_setup_config(
            config,
            access_code_file_secret=access_code if access_code_file else None,
            printer_name=printer_name,
        )
    except OSError as exc:
        message = f"Could not write setup files: {_exception_for_message(exc)}"
        _setup_file_error(
            args,
            message,
            **_setup_path_details(config_path=_config_path(), access_code_file=access_code_file),
        )
    _warn_if_slicer_missing(orca_slicer, profiles_dir, printer_model=config.get("model"))
    if _namespace_get(args, "json", False):
        emit_json(_setup_summary(config, printer_name=printer_name, written=written, fingerprint=fingerprint_info))


def _cmd_setup(args):
    """Guided setup to discover printer and generate config."""
    from bambu_cli.setup_cmd.migrate import _cmd_migrate_access_code

    if _namespace_get(args, "migrate_access_code", False):
        _cmd_migrate_access_code(args)
        return
    if _setup_args_provided(args):
        _cmd_setup_noninteractive(args)
        return

    if not sys.stdin.isatty():
        message = (
            "Interactive setup cannot run in a headless environment. "
            "Run setup non-interactively with --printer-ip, --serial, and --access-code-file, for example:\n"
            "  plate setup --printer-ip 192.168.1.42 --serial 01S00A000000000 "
            "--access-code-file ~/.bambu_access"
        )
        abort(
            message,
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="validate",
        )

    _cmd_setup_interactive(args)
