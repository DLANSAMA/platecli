"""The `config` command: show, validate, list, switch, or remove printer profiles."""

import json
import os

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.config import (
    config_has_inline_secret,
    is_multi_printer_config,
    read_config_json,
    resolve_printer_config,
    resolve_requested_printer,
)
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR, EXIT_FILE_ERROR, EXIT_SUCCESS
from bambu_cli.errors import abort
from bambu_cli.jsonio import redact_url_credentials
from bambu_cli.logging_utils import logger
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.setup_cmd.common import _config_path, _scrub_config_backup, _secure_write_json
from bambu_cli.setup_cmd.preflight import collect_preflight_checks
from bambu_cli.utils import emit_json, emit_json_error

# The subset of preflight checks that judge config.json itself (not the local
# install): `config validate` reports exactly these.
CONFIG_CHECK_NAMES = {
    "config",
    "config-permissions",
    "insecure-tls",
    "printer-ip",
    "serial",
    "printer-model",
    "slicing-support",
    "timeouts",
    "cert-fingerprint",
    "camera-port",
    "access-code",
    "access-code-inline-conflict",
    "access-code-permissions",
    "orca-slicer",
    "profiles-dir",
}

_REDACTED_CONFIG_KEYS = ("access_code",)


def _is_url_key(key):
    return isinstance(key, str) and (key == "url" or key.endswith("_url"))


def _redact_params(text):
    """Replace every ``k=v`` value (and bare item) in a query/fragment with ``<redacted>``."""
    items = []
    for item in text.split("&"):
        name, eq, value = item.partition("=")
        if eq:
            items.append(f"{name}={'<redacted>' if value else ''}")
        else:
            items.append("<redacted>" if item else item)
    return "&".join(items)


def _redact_url_secrets(value):
    """Strip userinfo, then redact every query and fragment value, on the raw string."""
    value = redact_url_credentials(value)
    if "?" not in value and "#" not in value:
        return value
    rest, hash_, fragment = value.partition("#")
    base, question, query = rest.partition("?")
    out = base
    if question:
        out += "?" + _redact_params(query)
    if hash_:
        out += "#" + _redact_params(fragment)
    return out


def _redact_entry(entry):
    """Return a redacted shallow copy of one config or printer-profile dict."""
    redacted = dict(entry)
    for key in _REDACTED_CONFIG_KEYS:
        if redacted.get(key):
            redacted[key] = "<redacted>"
    for key, value in redacted.items():
        if _is_url_key(key) and isinstance(value, str):
            redacted[key] = _redact_url_secrets(value)
    return redacted


def _redacted_config(config):
    """Return a copy of the config dict safe to print (no secret values).

    ``access_code`` is replaced outright; URL-valued keys (``camera_stream_url``
    and any other ``*_url``) keep their address but lose any ``user:password@``
    and every query-string and fragment value (names and order are kept).
    Applies to both top-level keys and every entry under ``printers``.
    """
    redacted = _redact_entry(config)
    printers = redacted.get("printers")
    if isinstance(printers, dict):
        redacted["printers"] = {
            name: _redact_entry(profile) if isinstance(profile, dict) else profile for name, profile in printers.items()
        }
    return redacted


def _read_config_or_abort(args, action):
    """Read config.json for a `config` subcommand, emitting a structured error on failure."""
    config_path = _expand_path(_config_path())
    if not os.path.exists(config_path):
        message = f"Config not found at {_display_path(config_path)}. Run `setup` first."
        emit_json_error(
            args,
            "config",
            EXIT_CONFIG_ERROR,
            message,
            failed_step="config",
            action=action,
            config_path=_display_path(config_path),
        )
    try:
        # utf-8-sig via the canonical reader: a Windows-editor BOM must not make
        # `config` subcommands reject the exact file every other command loads fine.
        return config_path, read_config_json(config_path)
    except (OSError, ValueError) as exc:
        message = f"Could not read config: {_exception_for_message(exc)}"
        emit_json_error(
            args,
            "config",
            EXIT_CONFIG_ERROR,
            message,
            failed_step="config",
            action=action,
            config_path=_display_path(config_path),
        )


def _profile_model(entry):
    for key in ("model", "printer_model"):
        value = entry.get(key)
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                return cleaned
    return None


def _profile_nozzle(entry):
    for key in ("nozzle", "nozzle_size"):
        value = entry.get(key)
        if value is not None:
            cleaned = str(value).strip()
            if cleaned:
                return cleaned
    return "0.4"


def _profile_storage_kind(entry):
    if isinstance(entry.get("access_code_file"), str) and entry["access_code_file"].strip():
        return "file"
    if entry.get("access_code"):
        return "inline"
    return "none"


def _cmd_config_show(args):
    config_path, config = _read_config_or_abort(args, "show")
    requested_printer = resolve_requested_printer(args)
    if requested_printer is not None:
        effective, _ = resolve_printer_config(config, printer_name=requested_printer)
        redacted = _redacted_config(effective)
    else:
        redacted = _redacted_config(config)
    if _namespace_get(args, "json", False):
        from bambu_cli.contracts import ConfigCmd

        emit_json(
            ConfigCmd(
                status="ok",
                command="config",
                action="show",
                config_path=_display_path(config_path),
                config=redacted,
                printer=requested_printer,
            )
        )
        return
    if requested_printer is not None:
        logger.info(f"📄 Config ({requested_printer}): {_display_path(config_path)}")
    else:
        logger.info(f"📄 Config: {_display_path(config_path)}")
    print(json.dumps(redacted, indent=2))


def _cmd_config_validate(args):
    requested_printer = resolve_requested_printer(args)
    if requested_printer is not None:
        raw_checks = collect_preflight_checks(printer_name=requested_printer, all_profiles=False)
    else:
        raw_checks = collect_preflight_checks(all_profiles=True)
    checks = [check for check in raw_checks if check["name"] in CONFIG_CHECK_NAMES]
    error_count = sum(1 for check in checks if check["status"] == "error")
    warning_count = sum(1 for check in checks if check["status"] == "warning")
    strict_failed = bool(_namespace_get(args, "strict", False) and warning_count)
    ok = error_count == 0 and not strict_failed
    exit_code = EXIT_SUCCESS if ok else EXIT_CONFIG_ERROR
    if ok:
        status = "ok"
    elif error_count:
        status = "error"
    else:
        status = "warning"

    if _namespace_get(args, "json", False):
        from bambu_cli.contracts import ConfigCmd

        emit_json(
            ConfigCmd(
                status=status,
                command="config",
                action="validate",
                exit_code=exit_code,
                ok=ok,
                errors=error_count,
                warnings=warning_count,
                strict=bool(_namespace_get(args, "strict", False)),
                config_path=_display_path(_config_path()),
                checks=checks,
                printer=requested_printer,
            )
        )
    else:
        logger.info(f"🧪 Validating {_display_path(_config_path())}")
        for check in checks:
            icon = {"ok": "✅", "warning": "⚠️ ", "error": "❌"}[check["status"]]
            logger.info(f"   {icon} {check['name']}: {check['message']}")
        if ok:
            logger.info("✅ Config is valid.")
        elif strict_failed and error_count == 0:
            logger.error(f"Config validation failed in strict mode: {warning_count} warning(s).")
        else:
            logger.error(f"Config validation failed: {error_count} error(s), {warning_count} warning(s).")

    if not ok:
        abort("", exit_code=exit_code)


def _cmd_config_list(args):
    from bambu_cli.contracts import ConfigCmd, PrinterProfileSummary

    config_path, config = _read_config_or_abort(args, "list")
    summaries: list[PrinterProfileSummary] = []
    default_printer: str | None = None

    is_multi = is_multi_printer_config(config)
    if is_multi:
        printers = config.get("printers")
        if not isinstance(printers, dict):
            message = "Invalid config.json: 'printers' must be a JSON object."
            emit_json_error(
                args,
                "config",
                EXIT_CONFIG_ERROR,
                message,
                failed_step="config",
                action="list",
                config_path=_display_path(config_path),
            )
        valid_printers = {name: entry for name, entry in printers.items() if isinstance(entry, dict)}
        raw_default = config.get("default_printer")
        if isinstance(raw_default, str) and raw_default.strip() in valid_printers:
            default_printer = raw_default.strip()
        elif len(valid_printers) == 1:
            default_printer = next(iter(valid_printers))
        for name, entry in valid_printers.items():
            summaries.append(
                PrinterProfileSummary(
                    name=name,
                    default=(name == default_printer),
                    printer_ip=entry.get("printer_ip") if isinstance(entry.get("printer_ip"), str) else None,
                    model=_profile_model(entry),
                    nozzle=_profile_nozzle(entry),
                    access_code_storage=_profile_storage_kind(entry),
                )
            )
    else:
        default_printer = "default"
        summaries.append(
            PrinterProfileSummary(
                name="default",
                default=True,
                printer_ip=config.get("printer_ip") if isinstance(config.get("printer_ip"), str) else None,
                model=_profile_model(config),
                nozzle=_profile_nozzle(config),
                access_code_storage=_profile_storage_kind(config),
            )
        )

    if _namespace_get(args, "json", False):
        emit_json(
            ConfigCmd(
                status="ok",
                command="config",
                action="list",
                config_path=_display_path(config_path),
                default_printer=default_printer,
                printers=summaries,
            )
        )
        return

    if not is_multi:
        item = summaries[0]
        model = item.model or "unknown"
        ip = item.printer_ip or "unconfigured"
        logger.info(f"🖨️  Configured printer — single-printer mode ({_display_path(config_path)}):")
        logger.info(f"   * single-printer config: {model} at {ip} ({item.nozzle}mm)")
        logger.info("   Tip: add a named printer profile with `plate setup --printer <name>`.")
        return

    logger.info(f"🖨️  Configured printers ({_display_path(config_path)}):")
    if not summaries:
        logger.info("   (none)")
        return
    for item in summaries:
        marker = "* " if item.default else "  "
        default_tag = " (default)" if item.default else ""
        model = item.model or "unknown"
        ip = item.printer_ip or "unconfigured"
        logger.info(f"   {marker}{item.name}{default_tag}: {model} at {ip} ({item.nozzle}mm)")


def _require_profile_name(args, action):
    name = _namespace_get(args, "name")
    if not isinstance(name, str) or not name.strip():
        message = f"`plate config {action}` requires a printer profile name."
        emit_json_error(
            args,
            "config",
            EXIT_COMMAND_ERROR,
            message,
            failed_step="parse",
            action=action,
        )
    return name.strip()


def _write_config_preserving_secret_hygiene(config_path, old_config, new_config):
    has_secret = config_has_inline_secret(old_config) or config_has_inline_secret(new_config)
    _secure_write_json(config_path, new_config, backup=not has_secret)
    if has_secret:
        _scrub_config_backup(config_path)


def _is_same_file(first, second):
    try:
        return os.path.samefile(first, second)  # sees through links and letter case
    except OSError:
        return os.path.abspath(first) == os.path.abspath(second)


def _own_secret_file_to_delete(config_path, profile_name, removed_profile, remaining):
    """The secret file of a removed profile, when platecli made it and nothing else uses it, else ``None``.

    platecli's own secret files sit next to config.json and are named
    ``access_code_<profile>`` (``access_code`` for the unnamed first printer,
    which becomes ``default``). A file anywhere else, or with another name, was
    chosen by the user and is never deleted. A file that another profile (or the
    top level) still names stays too.
    """
    from bambu_cli.config import resolve_access_code_path, sanitize_profile_filename

    raw = removed_profile.get("access_code_file") if isinstance(removed_profile, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    target = os.path.abspath(resolve_access_code_path(raw, config_path))
    config_dir = os.path.abspath(os.path.dirname(os.path.abspath(config_path)))
    own_names = {f"access_code_{sanitize_profile_filename(profile_name)}", "access_code"}
    if os.path.dirname(target) != config_dir or os.path.basename(target) not in own_names:
        return None
    for other in remaining:
        other_raw = other.get("access_code_file") if isinstance(other, dict) else None
        if (
            isinstance(other_raw, str)
            and other_raw.strip()
            and _is_same_file(resolve_access_code_path(other_raw, config_path), target)
        ):
            return None
    if not os.path.isfile(target) or os.path.islink(target):
        return None
    return target


def _require_multi_printer_profile(args, action, target, config_path, config):
    if not is_multi_printer_config(config):
        message = (
            f"Cannot {action} printer profile '{target}': config.json uses single-printer mode "
            "and has no named profiles. Add a named profile with `plate setup --printer <name>`."
        )
        emit_json_error(
            args,
            "config",
            EXIT_CONFIG_ERROR,
            message,
            failed_step="config",
            action=action,
            config_path=_display_path(config_path),
        )

    printers = config.get("printers")
    if not isinstance(printers, dict) or target not in printers:
        available = sorted(printers.keys()) if isinstance(printers, dict) else []
        available_text = ", ".join(available) if available else "(none)"
        message = f"Unknown printer profile '{target}'. Available profiles: {available_text}."
        emit_json_error(
            args,
            "config",
            EXIT_CONFIG_ERROR,
            message,
            failed_step="config",
            action=action,
            config_path=_display_path(config_path),
        )
    return printers


def _cmd_config_use(args):
    from bambu_cli.contracts import ConfigCmd

    target = _require_profile_name(args, "use")
    config_path, config = _read_config_or_abort(args, "use")
    _require_multi_printer_profile(args, "use", target, config_path, config)

    updated = dict(config)
    updated["default_printer"] = target
    try:
        _write_config_preserving_secret_hygiene(config_path, config, updated)
    except OSError as exc:
        message = f"Could not write config: {_exception_for_message(exc)}"
        emit_json_error(
            args,
            "config",
            EXIT_FILE_ERROR,
            message,
            failed_step="write",
            action="use",
            config_path=_display_path(config_path),
        )

    if _namespace_get(args, "json", False):
        emit_json(
            ConfigCmd(
                status="ok",
                command="config",
                action="use",
                config_path=_display_path(config_path),
                printer=target,
                default_printer=target,
            )
        )
        return
    logger.info(f"✅ Default printer set to '{target}'.")


def _cmd_config_remove(args):
    from bambu_cli.contracts import ConfigCmd

    target = _require_profile_name(args, "remove")
    config_path, config = _read_config_or_abort(args, "remove")
    printers = _require_multi_printer_profile(args, "remove", target, config_path, config)

    if not _namespace_get(args, "confirm", False):
        logger.warning(
            f"⚠️  This will REMOVE printer profile '{target}' from {_display_path(config_path)}. "
            f"Run `plate config remove {target} --confirm` to proceed."
        )
        if _namespace_get(args, "json", False):
            emit_json(
                ConfigCmd(
                    status="confirmation_required",
                    command="config",
                    action="remove",
                    config_path=_display_path(config_path),
                    printer=target,
                    next_command=["config", "remove", target, "--confirm", "--json"],
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)

    updated = dict(config)
    new_printers = {k: v for k, v in printers.items() if k != target}
    updated["printers"] = new_printers
    remaining = list(new_printers.keys())
    if not remaining:
        # Nothing is configured any more: leave a valid, empty file (shared
        # settings such as the slicer path stay) rather than {"printers": {}}.
        updated.pop("printers", None)
        updated.pop("default_printer", None)
    raw_default = updated.get("default_printer")
    cur_default = raw_default.strip() or None if isinstance(raw_default, str) else None
    new_default: str | None = cur_default
    default_cleared = False
    if len(remaining) == 1:
        new_default = remaining[0]
        updated["default_printer"] = new_default
    elif len(remaining) == 0 or cur_default == target or (cur_default is not None and cur_default not in new_printers):
        default_cleared = len(remaining) >= 2 and cur_default is not None
        new_default = None
        updated.pop("default_printer", None)
    elif cur_default is None:
        new_default = None
        updated.pop("default_printer", None)

    secret_file = _own_secret_file_to_delete(config_path, target, printers.get(target), new_printers.values())
    try:
        _write_config_preserving_secret_hygiene(config_path, config, updated)
    except OSError as exc:
        message = f"Could not write config: {_exception_for_message(exc)}"
        emit_json_error(
            args,
            "config",
            EXIT_FILE_ERROR,
            message,
            failed_step="write",
            action="remove",
            config_path=_display_path(config_path),
        )
    removed_secret = None
    if secret_file:
        try:
            os.unlink(secret_file)
            removed_secret = _display_path(secret_file)
        except OSError as exc:
            logger.warning(f"⚠️  Could not delete {_display_path(secret_file)}: {_exception_for_message(exc)}")

    if _namespace_get(args, "json", False):
        emit_json(
            ConfigCmd(
                status="ok",
                command="config",
                action="remove",
                config_path=_display_path(config_path),
                removed=target,
                removed_secret_file=removed_secret,
                default_printer=new_default if isinstance(new_default, str) else None,
                remaining_printers=remaining,
            )
        )
        return
    logger.info(f"✅ Removed printer profile '{target}'.")
    if removed_secret:
        logger.info(f"   Deleted its access code file {removed_secret}.")
    if not remaining:
        logger.info("   No printers are configured now. Run `plate setup --printer <name>` to add one.")
    if isinstance(new_default, str) and new_default:
        logger.info(f"   Default printer: {new_default}")
    elif default_cleared:
        logger.info(
            "   Default printer cleared (multiple profiles remain). "
            "Run `plate config use <name>` to select a new default or pass `--printer <name>`."
        )
    elif len(remaining) >= 2:
        logger.info(
            "   No default printer is set. "
            "Run `plate config use <name>` to select a default or pass `--printer <name>`."
        )


def _cmd_config(args):
    """Dispatch `config show` / `validate` / `list` / `use` / `remove`."""
    action = _namespace_get(args, "action")
    if action == "show":
        _cmd_config_show(args)
    elif action == "list":
        _cmd_config_list(args)
    elif action == "use":
        _cmd_config_use(args)
    elif action == "remove":
        _cmd_config_remove(args)
    else:
        _cmd_config_validate(args)
