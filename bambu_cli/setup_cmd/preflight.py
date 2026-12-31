"""The `preflight` command: local install/config readiness checks."""

import importlib.util
import os
import platform
import shutil
import stat
import sys

from bambu_cli.config import _access_code_value_problem, load_config
from bambu_cli.constants import EXIT_CONFIG_ERROR, EXIT_SUCCESS
from bambu_cli.context import insecure_tls_reading
from bambu_cli.errors import abort
from bambu_cli.logging_utils import logger

# load_config, _config_path, and _display_path are bound at module level so
# tests can patch them here (bambu_cli.setup_cmd.preflight.<name>).
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.setup_cmd.common import _config_path, _looks_like_placeholder
from bambu_cli.utils import emit_json


def _module_available(name):
    try:
        if importlib.util.find_spec(name) is not None:
            return True
    except (ImportError, ValueError, AttributeError):
        pass
    return name in sys.modules


def _preflight_result(status, name, message, detail=None):
    result = {"status": status, "name": name, "message": message}
    if detail is not None:
        result["detail"] = detail
    return result


def _norm_path(path):
    """Normalize *path* for case-insensitive / separator-normalized comparison."""
    try:
        return os.path.normcase(os.path.abspath(path))
    except (TypeError, ValueError, OSError):
        return path


def _same_path(left, right):
    """Return True when two path strings resolve to the same normalized location."""
    return _norm_path(left) == _norm_path(right)


def _safe_exists(path):
    """Like ``os.path.exists``, returning False on invalid paths (e.g. NUL bytes)."""
    try:
        return os.path.exists(path)
    except ValueError:
        return False


def _safe_isdir(path):
    """Like ``os.path.isdir``, returning False on invalid paths (e.g. NUL bytes)."""
    try:
        return os.path.isdir(path)
    except ValueError:
        return False


def _safe_isfile(path):
    """Like ``os.path.isfile``, returning False on invalid paths (e.g. NUL bytes)."""
    try:
        return os.path.isfile(path)
    except ValueError:
        return False


def _file_permission_check(path, name):
    """Return a preflight warning when a local secret-bearing file is too open."""
    if sys.platform == "win32" or not path:
        return None
    try:
        mode = stat.S_IMODE(os.stat(_expand_path(path)).st_mode)
    except (OSError, ValueError):
        return None
    display = _display_path(path)
    if mode & 0o077:
        return _preflight_result(
            "warning",
            name,
            f"{display} is readable by group/other users; run `chmod 600 {display}`.",
            {"mode": oct(mode)},
        )
    return _preflight_result("ok", name, f"{display} permissions are restricted.", {"mode": oct(mode)})


def _rtsp_camera_models_text():
    """The models whose camera streams RTSP (no direct grab), from the printer table."""
    from bambu_cli.printer_models import PRINTER_MODELS

    return ", ".join(model.short_name for model in PRINTER_MODELS.values() if not model.direct_camera)


def _printer_model_check(cfg):
    """Error when config.json names a printer platecli has no profile mapping for.

    The slicer refuses such a model too; reporting it here lets `config validate`
    catch it before a print is attempted.
    """
    from bambu_cli.config import resolve_printer_model, supported_models_text

    raw = cfg.get("model", cfg.get("printer_model"))
    resolved = resolve_printer_model(raw)
    if resolved is None and (raw is None or not str(raw).strip()):
        return _preflight_result(
            "error",
            "printer-model",
            "The printer model is not set. Slicing and starting prints are refused until it is. "
            "Set it with: plate setup --model <MODEL> (add --printer <name> for a named profile). "
            f"Models: {supported_models_text()}.",
        )
    if resolved is None:
        return _preflight_result(
            "error",
            "printer-model",
            f"Unknown printer model {raw!r}. Supported models: {supported_models_text()}. "
            'Slicing is refused until "model" names your printer.',
        )
    return _preflight_result("ok", "printer-model", f"Printer model is {resolved}.")


def _slicing_support_check(cfg):
    """A warning when the configured printer is dual-nozzle, which platecli cannot slice for yet; else ``None``."""
    from bambu_cli.config import resolve_printer_model
    from bambu_cli.printer_models import capabilities_for_model

    resolved = resolve_printer_model(cfg.get("model", cfg.get("printer_model")))
    if resolved is None:
        return None  # not set or unknown: the printer-model check reports it
    capabilities = capabilities_for_model(resolved)
    if capabilities.can_slice or not capabilities.slice_refusal:
        return None
    return _preflight_result("warning", "slicing-support", capabilities.slice_refusal)


def _profiles_dir_check(profiles_dir, printer_model, nozzle_size):
    """Check that a slice would find its machine profile in *profiles_dir*.

    The folder existing is not enough: OrcaSlicer 2.5.x keeps a ``profiles/BBL``
    folder that holds no printer profiles at all (they are packed in
    ``BBL.opc``), and a loose tree may not have this printer or nozzle. So this
    walks the path ``plate slice`` walks: the same resolver, then the same
    machine-profile file.
    """
    from bambu_cli.config import MODEL_MAPPING, detect_profiles_dir
    from bambu_cli.errors import BambuError
    from bambu_cli.slicer.packed_profiles import packed_cache_path, resolve_profiles_dir
    from bambu_cli.slicer.profiles import machine_profile_path, min_orca_hint

    shown = _display_path(profiles_dir)
    try:
        effective = resolve_profiles_dir(profiles_dir)
    except BambuError as exc:
        return _preflight_result("error", "profiles-dir", str(exc))
    packed = packed_cache_path(profiles_dir)
    source = f"{shown} (packed in {os.path.basename(packed)})" if packed else shown

    def _other_install_hint():
        detected = detect_profiles_dir()
        if detected and not _same_path(detected, profiles_dir):
            return f' Detected profiles at {_display_path(detected)} — set "profiles_dir" to this in config.json.'
        return ""

    if not _safe_isdir(os.path.join(effective, "machine")):
        return _preflight_result(
            "error",
            "profiles-dir",
            f"{shown} holds no OrcaSlicer printer profiles (no machine/ folder). Point "
            '"profiles_dir" at the resources/profiles/BBL folder of an OrcaSlicer install.' + _other_install_hint(),
        )
    model_info = MODEL_MAPPING.get(printer_model)
    if model_info is None:
        # The printer-model check reports the unknown model; there is no
        # machine profile to look for until it is fixed.
        return _preflight_result("ok", "profiles-dir", f"OrcaSlicer profiles found at {source}.")
    full_name = model_info["full_name"]
    machine = machine_profile_path(effective, full_name, nozzle_size)
    if not _safe_isfile(machine):
        return _preflight_result(
            "error",
            "profiles-dir",
            f"OrcaSlicer profiles at {source} have no machine profile for {full_name} with a "
            f'{nozzle_size} mm nozzle ({os.path.basename(machine)}). Check "model" and "nozzle" in '
            "config.json, or point profiles_dir at an OrcaSlicer install that has this printer."
            + min_orca_hint(printer_model)
            + _other_install_hint(),
        )
    return _preflight_result(
        "ok",
        "profiles-dir",
        f"OrcaSlicer profiles found at {source}, with a machine profile for {full_name} and a {nozzle_size} mm nozzle.",
    )


def _timeouts_check(cfg):
    """Error when a *_timeout key in config.json is not positive, finite seconds."""
    from bambu_cli.config import TIMEOUT_CONFIG_KEYS, config_timeout_problem

    problems = []
    for key in TIMEOUT_CONFIG_KEYS:
        if key in cfg:
            problem = config_timeout_problem(cfg[key])
            if problem:
                problems.append(f"{key}: {problem}")
    if problems:
        return _preflight_result(
            "error", "timeouts", "Invalid timeout in config.json (the default is used instead): " + "; ".join(problems)
        )
    return _preflight_result("ok", "timeouts", "Configured timeouts are valid.")


def _cert_fingerprint_check(cfg):
    """Error when a present ``cert_fingerprint`` cannot work as a pin."""
    from bambu_cli.tlspin import fingerprint_config_problem

    problem = fingerprint_config_problem(cfg.get("cert_fingerprint"))
    if problem:
        return _preflight_result("error", "cert-fingerprint", f"config.json {problem}.")
    return _preflight_result("ok", "cert-fingerprint", "Certificate pin is valid or not set.")


def _camera_port_check(cfg):
    """Error when ``camera_port`` is neither a docker port spec nor a 1-65535 integer."""
    from bambu_cli.context import camera_port_problem

    if "camera_port" in cfg:
        problem = camera_port_problem(cfg["camera_port"])
        if problem:
            return _preflight_result("error", "camera-port", f"config.json 'camera_port': {problem}.")
    return _preflight_result("ok", "camera-port", "camera_port is valid or not set.")


def _tag_check(check, profile_name):
    """Annotate a check dict with its printer profile name when validating multiple profiles."""
    if not profile_name:
        return check
    tagged = dict(check)
    tagged["message"] = f"[{profile_name}] {check['message']}"
    detail = dict(check.get("detail") or {})
    detail["printer"] = profile_name
    tagged["detail"] = detail
    return tagged


def _collect_profile_checks(cfg, profile_name=None):
    """Collect per-printer config checks for a single resolved printer config dict."""
    checks = []
    if "insecure_tls" in cfg and not isinstance(cfg["insecure_tls"], bool):
        # Say what the runtime actually does, using the same reading it uses.
        reading = insecure_tls_reading(cfg["insecure_tls"])
        if reading is None:
            outcome = "it is ignored and TLS certificate validation stays ENABLED"
        elif reading:
            outcome = "it is honoured as true and TLS certificate validation is DISABLED"
        else:
            outcome = "it is read as false and TLS certificate validation stays ENABLED"
        checks.append(
            _tag_check(
                _preflight_result(
                    "warning",
                    "insecure-tls",
                    f"config.json 'insecure_tls' is not a JSON boolean ({cfg['insecure_tls']!r}); "
                    f"{outcome}. Use true/false.",
                ),
                profile_name,
            )
        )
    printer_ip = cfg.get("printer_ip")
    if printer_ip is not None and not isinstance(printer_ip, str):
        checks.append(
            _tag_check(
                _preflight_result(
                    "error", "printer-ip", "config.json 'printer_ip' must be a string address or hostname."
                ),
                profile_name,
            )
        )
    elif _looks_like_placeholder(printer_ip, {"0.0.0.0", "192.168.0.XXX", "PRINTER_IP"}):
        checks.append(
            _tag_check(
                _preflight_result("error", "printer-ip", "Config must contain a real printer_ip or hostname."),
                profile_name,
            )
        )
    else:
        checks.append(_tag_check(_preflight_result("ok", "printer-ip", "Printer address is configured."), profile_name))

    serial = cfg.get("serial")
    if serial is not None and not isinstance(serial, str):
        checks.append(
            _tag_check(
                _preflight_result("error", "serial", "config.json 'serial' must be a string."),
                profile_name,
            )
        )
    elif _looks_like_placeholder(serial, {"UNKNOWN", "YOUR_SERIAL", "YOUR_PRINTER_SERIAL", "<REDACTED>"}):
        checks.append(
            _tag_check(
                _preflight_result("error", "serial", "Config must contain the printer serial number."),
                profile_name,
            )
        )
    else:
        checks.append(_tag_check(_preflight_result("ok", "serial", "Printer serial is configured."), profile_name))

    checks.append(_tag_check(_printer_model_check(cfg), profile_name))
    slicing_support = _slicing_support_check(cfg)
    if slicing_support:
        checks.append(_tag_check(slicing_support, profile_name))
    checks.append(_tag_check(_timeouts_check(cfg), profile_name))
    checks.append(_tag_check(_cert_fingerprint_check(cfg), profile_name))
    checks.append(_tag_check(_camera_port_check(cfg), profile_name))

    access_code = cfg.get("access_code")
    has_inline_code = bool(access_code)
    access_file = cfg.get("access_code_file")
    if access_file is not None and not isinstance(access_file, str):
        access_file = None  # not a path: treated as unset, as at runtime
    if access_file:
        from bambu_cli.config import access_code_cwd_hint, resolve_access_code_path

        expanded = resolve_access_code_path(access_file)
        cwd_hint = access_code_cwd_hint(access_file)
        if cwd_hint:
            checks.append(_tag_check(_preflight_result("error", "access-code", cwd_hint), profile_name))
        elif _safe_exists(expanded):
            try:
                with open(expanded, encoding="utf-8-sig") as f:
                    access_code_problem = _access_code_value_problem(f.read().strip())
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                access_code_problem = f"Access code file could not be read: {_exception_for_message(exc)}"
            if access_code_problem:
                checks.append(_tag_check(_preflight_result("error", "access-code", access_code_problem), profile_name))
            else:
                checks.append(
                    _tag_check(
                        _preflight_result(
                            "ok",
                            "access-code",
                            "Access code file exists and contains a non-placeholder value.",
                            {"access_code_file": access_file},
                        ),
                        profile_name,
                    )
                )
                access_permissions = _file_permission_check(expanded, "access-code-permissions")
                if access_permissions:
                    checks.append(_tag_check(access_permissions, profile_name))
                if has_inline_code:
                    checks.append(
                        _tag_check(
                            _preflight_result(
                                "warning",
                                "access-code-inline-conflict",
                                "config.json has BOTH an inline access_code and an access_code_file; "
                                "the file is used and the inline value is ignored. Remove the stale "
                                "inline key (run: plate setup --migrate-access-code).",
                            ),
                            profile_name,
                        )
                    )
        else:
            checks.append(
                _tag_check(
                    _preflight_result(
                        "error", "access-code", f"Access code file not found: {_display_path(access_file)}"
                    ),
                    profile_name,
                )
            )
    elif "access_code" in cfg and not isinstance(access_code, str):
        checks.append(
            _tag_check(
                _preflight_result(
                    "error", "access-code", "config.json 'access_code' must be a string (or use access_code_file)."
                ),
                profile_name,
            )
        )
    elif has_inline_code and _access_code_value_problem(access_code):
        checks.append(
            _tag_check(_preflight_result("error", "access-code", _access_code_value_problem(access_code)), profile_name)
        )
    elif has_inline_code:
        checks.append(
            _tag_check(
                _preflight_result(
                    "warning",
                    "access-code",
                    "config.json contains an inline access_code; move it to an access_code_file "
                    "(run: plate setup --migrate-access-code or edit config). "
                    "Inline support will be removed in a future release.",
                ),
                profile_name,
            )
        )
    else:
        checks.append(
            _tag_check(
                _preflight_result("error", "access-code", "Config must contain access_code or access_code_file."),
                profile_name,
            )
        )
    return checks


def _expand_str_path(value):
    """Expand a string path; return ``""`` for ``None`` and ``None`` for non-string values."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    return _expand_path(value)


def collect_preflight_checks(printer_name=None, *, all_profiles=False):
    """Collect local install/config checks without contacting the printer."""
    from bambu_cli.config import (
        is_multi_printer_config,
        read_config_json,
        resolve_printer_config,
    )
    from bambu_cli.context import Settings, current_config, current_settings
    from bambu_cli.errors import BambuError, ConfigError
    from bambu_cli.protocols import mqtt as mqtt_protocol
    from bambu_cli.slicer import _slicer_executable_problem

    checks = []
    py_version = ".".join(str(part) for part in sys.version_info[:3])
    checks.append(_preflight_result("ok", "python", f"Python {py_version} is supported."))

    if mqtt_protocol.mqtt is not None or _module_available("paho.mqtt.client"):
        checks.append(_preflight_result("ok", "paho-mqtt", "paho-mqtt is available."))
    else:
        checks.append(
            _preflight_result(
                "error",
                "paho-mqtt",
                "Missing Python package: paho-mqtt. Reinstall the package "
                "(e.g. `uv pip install -e .` from a source checkout, or `pip install platecli`).",
            )
        )

    if _module_available("zeroconf"):
        checks.append(_preflight_result("ok", "zeroconf", "zeroconf is available for network discovery."))
    else:
        checks.append(
            _preflight_result(
                "warning",
                "zeroconf",
                "zeroconf is not installed; guided setup still works with manual printer details.",
            )
        )

    cfg = None
    config_error = None
    profile_error = None
    try:
        if printer_name is not None:
            cfg = load_config(exit_on_fail=False, printer_name=printer_name)
        else:
            cfg = load_config(exit_on_fail=False)
    except BambuError as exc:
        if printer_name is not None:
            raise
        profile_error = str(exc)
        try:
            cfg = read_config_json(_config_path())
        except (OSError, ValueError):
            cfg = None
            config_error = str(exc)

    validated_profiles = []
    if isinstance(cfg, dict):
        checks.append(_preflight_result("ok", "config", f"Config found at {_display_path(_config_path())}."))
        config_permissions = _file_permission_check(_config_path(), "config-permissions")
        if config_permissions:
            checks.append(config_permissions)

        if is_multi_printer_config(cfg):
            printers = cfg.get("printers")
            if not isinstance(printers, dict) or not printers:
                checks.append(
                    _preflight_result(
                        "error",
                        "config",
                        profile_error or "config.json 'printers' must be a non-empty object of printer profiles.",
                    )
                )
            elif all_profiles and printer_name is None:
                default_name = cfg.get("default_printer")
                if isinstance(default_name, str):
                    default_name = default_name.strip() or None
                if default_name is not None and (not isinstance(default_name, str) or default_name not in printers):
                    checks.append(
                        _preflight_result(
                            "error",
                            "config",
                            f"default_printer {default_name!r} does not match any profile in printers "
                            f"({', '.join(sorted(printers))}).",
                        )
                    )
                for pname, pdata in printers.items():
                    if not isinstance(pdata, dict):
                        checks.append(
                            _tag_check(
                                _preflight_result("error", "config", "Profile entry must be a JSON object."),
                                pname,
                            )
                        )
                        continue
                    effective_cfg, _ = resolve_printer_config(cfg, printer_name=pname)
                    checks.extend(_collect_profile_checks(effective_cfg, profile_name=pname))
                    validated_profiles.append((pname, effective_cfg))
            else:
                if profile_error:
                    checks.append(_preflight_result("error", "config", profile_error))
                else:
                    effective_cfg = current_config()
                    checks.extend(_collect_profile_checks(effective_cfg))
        else:
            if profile_error:
                checks.append(_preflight_result("error", "config", profile_error))
            checks.extend(_collect_profile_checks(cfg))
    elif config_error is not None:
        checks.append(_preflight_result("error", "config", config_error))
    elif _safe_exists(_config_path()):
        # The file is right there — it just did not parse. Saying "not found"
        # here sends the user to `setup`, which would overwrite it.
        checks.append(
            _preflight_result(
                "error",
                "config",
                f"Config at {_display_path(_config_path())} exists but could not be read as JSON. "
                "Fix the file (a UTF-8 byte-order mark or a trailing comma is the usual cause) "
                "rather than re-running `setup`, which would overwrite it.",
            )
        )
    else:
        checks.append(
            _preflight_result(
                "error", "config", f"Config not found at {_display_path(_config_path())}. Run `plate setup` first."
            )
        )

    settings = current_settings()
    cfg_for_paths = cfg if isinstance(cfg, dict) else (current_config() or {})
    from bambu_cli.config import detect_orca_slicer, detect_profiles_dir, orca_install_hint
    from bambu_cli.constants import DIRECT_CAMERA_MODELS as _DIRECT_CAMERA_MODELS
    from bambu_cli.printer_models import capabilities_for_model

    raw_printers = cfg.get("printers") if isinstance(cfg, dict) and is_multi_printer_config(cfg) else None
    profile_caps = []
    if validated_profiles:
        for pname, pcfg in validated_profiles:
            raw_entry = raw_printers.get(pname) if isinstance(raw_printers, dict) else None
            has_own_profiles_dir = isinstance(raw_entry, dict) and "profiles_dir" in raw_entry
            raw_pdir = pcfg.get("profiles_dir")
            pcfg_for_settings = (
                {k: v for k, v in pcfg.items() if k != "profiles_dir"}
                if raw_pdir is not None and not isinstance(raw_pdir, str)
                else pcfg
            )
            try:
                psettings = Settings.from_config(pcfg_for_settings)
            except ConfigError as exc:
                checks.append(_tag_check(_preflight_result("error", "config", str(exc)), pname))
                continue
            profile_caps.append(
                (pname, pcfg, psettings, capabilities_for_model(psettings.printer_model), has_own_profiles_dir)
            )
        any_can_slice = any(caps.can_slice for _, _, _, caps, _ in profile_caps) if profile_caps else True
    elif cfg and not profile_error:
        any_can_slice = capabilities_for_model(settings.printer_model).can_slice
    else:
        any_can_slice = True

    if not any_can_slice:
        if validated_profiles:
            model_note = "the configured dual-nozzle printer profiles"
        else:
            model_note = f"{settings.printer_model} (dual-nozzle)"
        checks.append(
            _preflight_result(
                "ok",
                "orca-slicer",
                f"OrcaSlicer is not required for {model_note}: slicing is not supported on dual-nozzle models.",
            )
        )
        checks.append(
            _preflight_result(
                "ok",
                "profiles-dir",
                f"OrcaSlicer profiles are not required for {model_note}: slicing is not supported on dual-nozzle models.",
            )
        )
    else:
        raw_orca = cfg_for_paths.get("orca_slicer", settings.orca_slicer)
        orca_path = _expand_str_path(raw_orca)
        if orca_path is None:
            checks.append(
                _preflight_result(
                    "error",
                    "orca-slicer",
                    f"config.json 'orca_slicer' must be a string, not {type(raw_orca).__name__}.",
                )
            )
        elif not orca_path:
            message = (
                "OrcaSlicer path is not configured. Run `plate setup` to create a config, or add "
                '"orca_slicer": "/path/to/OrcaSlicer" to config.json, then re-run `plate preflight` '
                "(`plate config show` prints the config path in use)."
            )
            detected = detect_orca_slicer()
            if detected:
                message += (
                    f' Detected an OrcaSlicer at {_display_path(detected)} — set "orca_slicer" to this in config.json.'
                )
            else:
                message += f" {orca_install_hint()}"
            checks.append(_preflight_result("error", "orca-slicer", message))
        else:
            try:
                orca_problem = _slicer_executable_problem(orca_path)
            except ValueError:
                orca_problem = f"OrcaSlicer path is invalid: {_display_path(orca_path)}"
            if not orca_problem:
                checks.append(
                    _preflight_result("ok", "orca-slicer", f"OrcaSlicer found at {_display_path(orca_path)}.")
                )
            else:
                detected = detect_orca_slicer()
                if detected and not _same_path(detected, orca_path):
                    orca_problem += f' Detected an OrcaSlicer at {_display_path(detected)} — set "orca_slicer" to this in config.json.'
                # When nothing is detected, _slicer_executable_problem already
                # appended the install hint.
                checks.append(_preflight_result("error", "orca-slicer", orca_problem))

        raw_profiles = cfg_for_paths.get("profiles_dir", settings.profiles_dir)
        profiles_dir = _expand_str_path(raw_profiles)
        fallback_profiles = "" if profiles_dir is None else profiles_dir
        if profiles_dir is None:
            checks.append(
                _preflight_result(
                    "error",
                    "profiles-dir",
                    f"config.json 'profiles_dir' must be a string, not {type(raw_profiles).__name__}.",
                )
            )

        def _profile_overrides_profiles_dir(pcfg, has_own):
            if profiles_dir is None and not has_own:
                return False
            return _expand_str_path(pcfg.get("profiles_dir", fallback_profiles)) != fallback_profiles

        if profile_caps and (
            (profiles_dir and _safe_isdir(profiles_dir))
            or any(_profile_overrides_profiles_dir(pcfg, has_own) for _, pcfg, _, _, has_own in profile_caps)
        ):
            for pname, pcfg, psettings, caps, has_own in profile_caps:
                if not caps.can_slice:
                    checks.append(
                        _tag_check(
                            _preflight_result(
                                "ok",
                                "profiles-dir",
                                f"OrcaSlicer profiles are not required for {psettings.printer_model}: "
                                "slicing is not supported on dual-nozzle models.",
                            ),
                            pname,
                        )
                    )
                    continue
                if profiles_dir is None and not has_own:
                    continue
                raw_pdir = pcfg.get("profiles_dir", fallback_profiles)
                pdir = _expand_str_path(raw_pdir)
                if pdir is None:
                    checks.append(
                        _tag_check(
                            _preflight_result(
                                "error",
                                "profiles-dir",
                                f"config.json 'profiles_dir' must be a string, not {type(raw_pdir).__name__}.",
                            ),
                            pname,
                        )
                    )
                elif not pdir:
                    message = (
                        "OrcaSlicer profile directory is not configured. Run `plate setup` to create a config, or add "
                        '"profiles_dir": "/path/to/OrcaSlicer/resources/profiles/BBL" to config.json, then re-run '
                        "`plate preflight`."
                    )
                    detected_profiles = detect_profiles_dir()
                    if detected_profiles:
                        message += (
                            f' Detected profiles at {_display_path(detected_profiles)} — set "profiles_dir" '
                            "to this in config.json."
                        )
                    else:
                        message += f" {orca_install_hint()}"
                    checks.append(_tag_check(_preflight_result("error", "profiles-dir", message), pname))
                elif _safe_isdir(pdir):
                    checks.append(
                        _tag_check(
                            _profiles_dir_check(pdir, psettings.printer_model, psettings.nozzle_size),
                            pname,
                        )
                    )
                else:
                    message = f"OrcaSlicer BBL profiles not found at {_display_path(pdir)}."
                    detected_profiles = detect_profiles_dir()
                    if detected_profiles and not _same_path(detected_profiles, pdir):
                        message += (
                            f' Detected profiles at {_display_path(detected_profiles)} — set "profiles_dir" '
                            "to this in config.json."
                        )
                    elif not detected_profiles:
                        message += f" {orca_install_hint()}"
                    checks.append(_tag_check(_preflight_result("error", "profiles-dir", message), pname))
        elif profiles_dir is None:
            pass
        elif not profiles_dir:
            message = (
                "OrcaSlicer profile directory is not configured. Run `plate setup` to create a config, or add "
                '"profiles_dir": "/path/to/OrcaSlicer/resources/profiles/BBL" to config.json, then re-run '
                "`plate preflight`."
            )
            detected_profiles = detect_profiles_dir()
            if detected_profiles:
                message += f' Detected profiles at {_display_path(detected_profiles)} — set "profiles_dir" to this in config.json.'
            else:
                message += f" {orca_install_hint()}"
            checks.append(_preflight_result("error", "profiles-dir", message))
        elif _safe_isdir(profiles_dir):
            checks.append(_profiles_dir_check(profiles_dir, settings.printer_model, settings.nozzle_size))
        else:
            message = f"OrcaSlicer BBL profiles not found at {_display_path(profiles_dir)}."
            detected_profiles = detect_profiles_dir()
            if detected_profiles and not _same_path(detected_profiles, profiles_dir):
                message += f' Detected profiles at {_display_path(detected_profiles)} — set "profiles_dir" to this in config.json.'
            elif not detected_profiles:
                message += f" {orca_install_hint()}"
            checks.append(_preflight_result("error", "profiles-dir", message))

    if shutil.which("gmsh"):
        checks.append(_preflight_result("ok", "gmsh", "gmsh is available for STEP/STP conversion."))
    else:
        checks.append(
            _preflight_result(
                "warning", "gmsh", "gmsh not found; STEP/STP files cannot be converted. STL/3MF/G-code still work."
            )
        )

    if platform.system() == "Linux":
        if shutil.which("xvfb-run"):
            checks.append(_preflight_result("ok", "xvfb-run", "xvfb-run is available for headless Linux slicing."))
        else:
            checks.append(
                _preflight_result("warning", "xvfb-run", "xvfb-run not found; headless Linux slicing may fail.")
            )

    # Only printers whose camera streams RTSP need Docker for snapshots. The
    # direct-camera models capture over the printer's TLS camera port
    # (bambu_cli/protocols/camera.py), so warning them that "camera snapshots
    # will be unavailable" is simply false.
    # camera_direct_only refuses the streamer outright, so Docker is irrelevant on every
    # model -- reporting it as "available for snapshots" or warning that it is missing
    # would both be misleading.
    if settings.camera_direct_only:
        checks.append(
            _preflight_result(
                "ok",
                "docker",
                "camera_direct_only is set, so snapshots never use Docker; the "
                f"BambuP1Streamer fallback is refused (snapshots are unavailable on printers whose camera "
                f"streams RTSP: {_rtsp_camera_models_text()}).",
            )
        )
    elif shutil.which("docker"):
        checks.append(_preflight_result("ok", "docker", "Docker is available for optional camera snapshots."))
    elif settings.printer_model in _DIRECT_CAMERA_MODELS:
        checks.append(
            _preflight_result(
                "ok",
                "docker",
                f"Docker not found, but {settings.printer_model} captures snapshots directly; Docker is not needed.",
            )
        )
    else:
        checks.append(
            _preflight_result(
                "warning",
                "docker",
                "Docker not found; camera snapshots are unavailable on printers whose camera streams RTSP "
                f"({_rtsp_camera_models_text()}), which need the BambuP1Streamer container.",
            )
        )

    return checks


def _cmd_preflight(args):
    """Check local install readiness without contacting the printer."""
    from bambu_cli.config import resolve_requested_printer

    requested_printer = resolve_requested_printer(args)
    if requested_printer is not None:
        checks = collect_preflight_checks(printer_name=requested_printer)
    else:
        checks = collect_preflight_checks()
    error_count = sum(1 for check in checks if check["status"] == "error")
    warning_count = sum(1 for check in checks if check["status"] == "warning")
    strict_failed = bool(getattr(args, "strict", False) and warning_count)
    ok = error_count == 0 and not strict_failed
    exit_code = EXIT_SUCCESS if ok else EXIT_CONFIG_ERROR
    if ok:
        status = "ok"
    elif error_count:
        status = "error"
    else:
        status = "warning"

    if getattr(args, "json", False):
        from bambu_cli.contracts import Preflight

        emit_json(
            Preflight(status=status, command="preflight", checks=checks).to_payload(
                exit_code=exit_code,
                ok=ok,
                errors=error_count,
                warnings=warning_count,
                strict=bool(getattr(args, "strict", False)),
            )
        )
    else:
        logger.info("🧪 platecli preflight")
        for check in checks:
            icon = {"ok": "✅", "warning": "⚠️ ", "error": "❌"}[check["status"]]
            logger.info(f"   {icon} {check['name']}: {check['message']}")
        if error_count == 0 and not strict_failed:
            logger.info("✅ Preflight passed.")
        elif strict_failed and error_count == 0:
            logger.error(f"Preflight failed in strict mode: {warning_count} warning(s).")
        else:
            logger.error(f"Preflight failed: {error_count} error(s), {warning_count} warning(s).")

    if not ok:
        abort("", exit_code=exit_code)
