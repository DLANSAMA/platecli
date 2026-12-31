import json
import os
import re
import shutil
import sys

from bambu_cli import printer_models as _printer_models
from bambu_cli.errors import BambuError, ConfigError, abort
from bambu_cli.logging_utils import logger

# Per-printer keys that belong inside ``printers.<name>`` in multi-printer
# configs. Kept separate from shared top-level settings (``orca_slicer``,
# ``profiles_dir``, ``*_timeout``) so credentials and TLS pins from top level
# never silently bleed into a named profile.
PRINTER_PROFILE_KEYS = frozenset(
    {
        "printer_ip",
        "serial",
        "username",
        "mqtt_port",
        "model",
        "printer_model",
        "nozzle",
        "nozzle_size",
        "access_code",
        "access_code_file",
        "cert_fingerprint",
        "insecure_tls",
        "camera_image",
        "camera_container_name",
        "camera_port",
        "camera_stream_url",
        "camera_direct_only",
        "camera_allow_streamer",
    }
)

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def is_multi_printer_config(cfg):
    """Return True when ``cfg`` uses the multi-printer ``printers`` object."""
    return isinstance(cfg, dict) and "printers" in cfg


def validate_profile_name(name):
    """Validate and normalize a printer profile name.

    Raises ``ValueError`` when the name is empty, contains path separators or
    whitespace, or starts with a punctuation character.
    """
    cleaned = str(name or "").strip()
    if not cleaned or not _PROFILE_NAME_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(
            f"Invalid printer profile name {name!r}. "
            "Use letters, digits, hyphens, underscores, or dots (starting with a letter or digit)."
        )
    return cleaned


def sanitize_profile_filename(name):
    """Return a filesystem-safe filename suffix derived from a profile name."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "").strip()).strip("._-")
    return cleaned or "printer"


def has_unresolved_multi_printer(raw_cfg):
    """Return True when ``raw_cfg`` has multiple profiles and no ``default_printer``."""
    if not is_multi_printer_config(raw_cfg):
        return False
    printers = raw_cfg.get("printers")
    if not isinstance(printers, dict):
        return False
    if len(printers) <= 1:
        return False
    default_name = raw_cfg.get("default_printer")
    default_name = default_name.strip() or None if isinstance(default_name, str) else None
    return default_name is None


def default_camera_container_name(printer_name=None):
    """Return the default Docker container name for ``printer_name``.

    Flat single-printer configs (``printer_name=None``) keep the historical
    ``bambu_camera`` name. Named profiles receive a profile-scoped default
    ``bambu_camera_<sanitized>`` so two profiles never collide on one
    streamer container.
    """
    if printer_name:
        return f"{DEFAULT_CAMERA_CONTAINER_NAME}_{sanitize_profile_filename(printer_name)}"
    return DEFAULT_CAMERA_CONTAINER_NAME


def config_has_inline_secret(cfg):
    """Return True when ``cfg`` holds an inline ``access_code`` at top level or in any profile."""
    if not isinstance(cfg, dict):
        return False
    if cfg.get("access_code"):
        return True
    printers = cfg.get("printers")
    if isinstance(printers, dict):
        return any(isinstance(profile, dict) and bool(profile.get("access_code")) for profile in printers.values())
    return False


def resolve_requested_printer(args=None):
    """Return the explicitly requested printer profile name from CLI or env, or None.

    Precedence: ``--printer`` CLI flag first, ``PLATE_PRINTER`` env var second.
    """
    from bambu_cli.argutils import namespace_get as _namespace_get

    if args is not None:
        cli_printer = _namespace_get(args, "printer")
        if isinstance(cli_printer, str) and cli_printer.strip():
            return cli_printer.strip()
    env_printer = os.environ.get("PLATE_PRINTER")
    if isinstance(env_printer, str) and env_printer.strip():
        return env_printer.strip()
    return None


def resolve_printer_config(raw_cfg, printer_name=None):
    """Resolve ``raw_cfg`` into ``(effective_cfg, active_profile_name)``.

    Supports both flat single-printer configs (returns ``(raw_cfg, None)``) and
    multi-printer configs with a ``printers`` mapping and optional
    ``default_printer``.

    Resolution precedence for multi-printer configs:
    1. Explicit ``printer_name`` (from ``--printer`` or ``PLATE_PRINTER``)
    2. ``default_printer`` in ``config.json``
    3. Sole profile when ``printers`` has exactly one entry

    Raises ``BambuError(exit_code=EXIT_CONFIG_ERROR, failed_step="config")``
    when the requested profile does not exist or no target can be determined.
    """
    from bambu_cli.constants import EXIT_CONFIG_ERROR

    if not isinstance(raw_cfg, dict):
        return {}, None

    explicit = printer_name.strip() if isinstance(printer_name, str) and printer_name.strip() else None

    if "printers" not in raw_cfg:
        if explicit is not None:
            abort(
                f"Unknown printer profile '{explicit}'. "
                "No named printer profiles are configured in config.json "
                "(add one with `plate setup --printer <name>`).",
                exit_code=EXIT_CONFIG_ERROR,
                failed_step="config",
            )
        return dict(raw_cfg), None

    printers = raw_cfg.get("printers")
    if not isinstance(printers, dict):
        abort(
            "Invalid config.json: 'printers' must be a JSON object mapping profile names to printer settings.",
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="config",
        )

    available = sorted(printers.keys())
    available_text = ", ".join(available) if available else "(none)"

    if not printers:
        if explicit is not None:
            abort(
                f"Unknown printer profile '{explicit}'. Available profiles: {available_text}.",
                exit_code=EXIT_CONFIG_ERROR,
                failed_step="config",
            )
        abort(
            "No printer profiles configured in config.json. Run `plate setup --printer <name>` to add one.",
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="config",
        )

    default_name = raw_cfg.get("default_printer")
    default_name = default_name.strip() or None if isinstance(default_name, str) else None

    if explicit is not None:
        target_name = explicit
    elif default_name is not None:
        target_name = default_name
    elif len(printers) == 1:
        target_name = next(iter(printers))
    else:
        abort(
            f"Multiple printer profiles are configured ({available_text}), but no default_printer is set. "
            "Pass --printer <name>, set PLATE_PRINTER, or run `plate config use <name>`.",
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="config",
        )

    if target_name not in printers:
        abort(
            f"Unknown printer profile '{target_name}'. Available profiles: {available_text}.",
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="config",
        )

    profile = printers[target_name]
    if not isinstance(profile, dict):
        abort(
            f"Invalid printer profile '{target_name}' in config.json: profile entry must be a JSON object.",
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="config",
        )

    # Merge shared top-level settings with the selected profile. Never carry
    # top-level printer-specific keys into a named profile so credentials and
    # TLS pins cannot bleed across printers.
    effective = {
        key: value
        for key, value in raw_cfg.items()
        if key not in ("printers", "default_printer") and key not in PRINTER_PROFILE_KEYS
    }
    effective.update(profile)
    return effective, target_name


def _default_config_path():
    """Return the platform-native default config path, preferring an existing
    legacy ``~/.config/bambu/config.json`` for back-compat across installs."""
    from bambu_cli.paths import expand_path as _expand_path

    if os.environ.get("XDG_CONFIG_HOME") and sys.platform not in ("win32", "darwin"):
        return os.path.join(_expand_path(os.environ["XDG_CONFIG_HOME"]), "bambu", "config.json")
    legacy = _expand_path(os.path.join("~", ".config", "bambu", "config.json"))
    if os.path.exists(legacy):
        return legacy
    if sys.platform == "win32":
        base = _expand_path(os.environ.get("APPDATA") or os.path.join("~", "AppData", "Roaming"))
        return os.path.join(base, "bambu", "config.json")
    if sys.platform == "darwin":
        return _expand_path(os.path.join("~", "Library", "Application Support", "bambu", "config.json"))
    xdg = _expand_path(os.environ.get("XDG_CONFIG_HOME") or os.path.join("~", ".config"))
    return os.path.join(xdg, "bambu", "config.json")


CONFIG_PATH = _default_config_path()


def read_config_json(path):
    """Read a config.json file into a dict, tolerant of a UTF-8 BOM.

    The single canonical low-level config reader. Every command that re-opens
    config.json (``config show``, ``--migrate-access-code``, doctor's pin write,
    preflight) MUST route through here rather than calling ``open(...,
    encoding="utf-8")`` directly, so a Windows-editor BOM (PowerShell
    ``Set-Content -Encoding utf8``, Notepad "Save as UTF-8") does not make one
    command reject the exact file every other command loads fine.

    Mirrors ``load_config``'s ``utf-8-sig`` read. Raises ``FileNotFoundError``,
    ``OSError``, or ``ValueError`` (bad JSON, bad UTF-8, or a non-object document) to the caller — it does not enforce
    permissions or apply the config; use ``load_config`` for that.
    """
    from bambu_cli.paths import expand_path as _expand_path

    with open(_expand_path(path), encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("config.json must contain a JSON object")
    return data


def simulation_slicer_paths():
    """``orca_slicer`` / ``profiles_dir`` for a ``--sim`` run.

    Simulation fakes the printer, not the slicer, so local slicing still needs
    these two. Only they are read: no address, serial or credential reaches a
    simulated run, and a missing or malformed config falls back to detection
    instead of failing. A path that is not found stays ``""`` ("not configured").
    """
    from bambu_cli.paths import expand_path as _expand_path

    try:
        cfg = read_config_json(CONFIG_PATH)
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    paths = {}
    for key, detect in (("orca_slicer", detect_orca_slicer), ("profiles_dir", detect_profiles_dir)):
        configured = cfg.get(key)
        paths[key] = _expand_path(configured) if isinstance(configured, str) and configured else (detect() or "")
    return paths


def load_config(exit_on_fail=True, printer_name=None, allow_unresolved_multi=False):
    """Load printer config from the platform-native config path.

    Uses the module-level ``CONFIG_PATH`` (tests may patch
    ``bambu_cli.config.CONFIG_PATH``). When ``printer_name`` is supplied (or
    ``config.json`` contains a ``printers`` object), resolves the target
    profile and installs it on the active :class:`RuntimeContext`. When
    ``allow_unresolved_multi`` is True and ``printer_name`` is None, a
    multi-printer config without ``default_printer`` stores ``raw_config`` on
    the active :class:`RuntimeContext` instead of aborting so interactive
    workflows (``plate go`` / ``plate tui``) can prompt for a profile.
    """
    from bambu_cli.constants import EXIT_CONFIG_ERROR
    from bambu_cli.errors import abort
    from bambu_cli.paths import display_path as _display_path
    from bambu_cli.paths import exception_for_message as _exception_for_message

    config_path = CONFIG_PATH
    if not os.path.exists(config_path):
        if not exit_on_fail:
            return None
        logger.error(f"Config not found. Create {_display_path(config_path)}:")
        if sys.platform == "win32":
            orca_example = r"C:\Program Files\OrcaSlicer\orca-slicer.exe"
            profiles_example = r"C:\Program Files\OrcaSlicer\resources\profiles\BBL"
        elif sys.platform == "darwin":
            orca_example = "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"
            profiles_example = "/Applications/OrcaSlicer.app/Contents/Resources/profiles/BBL"
        else:
            orca_example = "~/tools/OrcaSlicer.AppImage"
            profiles_example = "~/tools/squashfs-root/resources/profiles/BBL"
        logger.info(
            json.dumps(
                {
                    "printer_ip": "192.168.0.XXX",
                    "serial": "YOUR_PRINTER_SERIAL",
                    "access_code_file": "~/.config/bambu/access_code",
                    "orca_slicer": orca_example,
                    "profiles_dir": profiles_example,
                },
                indent=2,
            )
        )
        abort("", exit_code=EXIT_CONFIG_ERROR)
    try:
        if sys.platform != "win32":
            # Best-effort permission hygiene: a chmod failure (EPERM on
            # exFAT/vfat/NTFS mounts with fmask, some network shares, or a
            # root-owned-but-readable file) must NOT block reading an otherwise
            # valid config, and must NOT be misreported downstream as invalid
            # JSON. Warn and continue — mirrors _enforce_secret_file_permissions.
            try:
                st = os.stat(config_path)
                if st.st_mode & 0o077:
                    logger.warning(
                        f"⚠️  Config file '{_display_path(config_path)}' has insecure, world-readable permissions! "
                        "It is highly recommended to restrict access: run 'chmod 600' on this file."
                    )
                    try:
                        os.chmod(config_path, 0o600)
                        logger.info(f"🔒 Automatically enforced 0600 permissions on {config_path}")
                    except OSError as e:
                        logger.warning(
                            f"Could not tighten permissions on {_display_path(config_path)} ({e}); "
                            "the config is still readable, but its permissions could not be secured."
                        )
            except OSError as e:
                # stat() itself failed — the file exists but cannot be inspected/read.
                raise ConfigError(
                    f"Error loading config: could not inspect {_display_path(config_path)}: "
                    f"{_exception_for_message(e)}. "
                    "Fix the file rather than re-running `plate setup`, which would overwrite it."
                ) from e
        # utf-8-sig, not utf-8: PowerShell's `Set-Content -Encoding utf8`, Notepad's
        # "Save as UTF-8" and most Windows editors prepend a BOM. Plain utf-8 leaves
        # it as ﻿, json.load raises, and the user is told their config does not
        # exist. utf-8-sig reads BOM and BOM-less files identically.
        with open(config_path, encoding="utf-8-sig") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ConfigError(
                f"Error loading config: {_display_path(config_path)} must contain a JSON object. "
                "Fix the file rather than re-running `plate setup`, which would overwrite it."
            )
        if allow_unresolved_multi and printer_name is None and has_unresolved_multi_printer(cfg):
            from bambu_cli.context import RuntimeContext, get_current, set_current

            prev = get_current()
            set_current(
                RuntimeContext(
                    raw_config=dict(cfg),
                    printer_name=None,
                    simulation=prev.simulation,
                    json_mode=prev.json_mode,
                    config_path=prev.config_path,
                )
            )
            return cfg
        apply_config(cfg, printer_name=printer_name)
        return cfg

    except BambuError:
        raise
    except json.JSONDecodeError as e:
        # A malformed config is NOT a missing config. Fail fast with a
        # structured ConfigError so callers never report "not configured" or
        # silently fall back to default printer settings.
        raise ConfigError(
            f"Error loading config: {_display_path(config_path)} exists but is not valid JSON: {e}. "
            "Fix the file rather than re-running `plate setup`, which would overwrite it."
        ) from e
    except Exception as e:
        raise ConfigError(
            f"Error loading config: {_display_path(config_path)} could not be read: "
            f"{_exception_for_message(e)}. "
            "Fix the file rather than re-running `plate setup`, which would overwrite it."
        ) from e


_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _first_existing_path(candidates):
    """Return the first existing path, otherwise the first candidate expanded."""
    from bambu_cli.paths import expand_path as _expand_path

    expanded = [_expand_path(path) for path in candidates if path]
    if not expanded:
        return None
    for path in expanded:
        if os.path.exists(path):
            return path
    return expanded[0]


def _orca_binary_candidates():
    """Likely OrcaSlicer binary locations for the current platform, best-first."""
    if sys.platform == "darwin":
        return [
            "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
            "~/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
        ]
    if sys.platform == "win32":
        # The current Windows installer lays down `orca-slicer.exe`; older builds
        # shipped `OrcaSlicer.exe`. Probe both per directory, hyphenated first.
        exe_names = ("orca-slicer.exe", "OrcaSlicer.exe")
        roots = [
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "OrcaSlicer"),
            os.path.join(
                os.environ.get("LOCALAPPDATA", os.path.join("~", "AppData", "Local")),
                "Programs",
                "OrcaSlicer",
            ),
        ]
        program_files_x86 = os.environ.get("PROGRAMFILES(X86)")
        if program_files_x86:
            roots.append(os.path.join(program_files_x86, "OrcaSlicer"))
        # A PATH entry is the fallback for an install in a custom location.
        on_path = [shutil.which(name) for name in ("orca-slicer", "OrcaSlicer")]
        return [os.path.join(root, name) for root in roots for name in exe_names] + on_path
    # Linux: anything already on PATH (distro package or Flatpak-exported wrapper)
    # first, then common package / Flatpak / AppImage install spots.
    candidates = [shutil.which(name) for name in ("orca-slicer", "OrcaSlicer", "orcaslicer")]
    candidates += [
        "/usr/bin/orca-slicer",
        "/usr/local/bin/orca-slicer",
        "/opt/OrcaSlicer/orca-slicer",
        # Current Flathub app id first so a present-day install wins; legacy id
        # kept below for users who installed before the Flathub rename.
        "/var/lib/flatpak/exports/bin/com.orcaslicer.OrcaSlicer",
        "~/.local/share/flatpak/exports/bin/com.orcaslicer.OrcaSlicer",
        "/var/lib/flatpak/exports/bin/io.github.softfever.OrcaSlicer",
        "~/.local/share/flatpak/exports/bin/io.github.softfever.OrcaSlicer",
        "~/Applications/OrcaSlicer.AppImage",
        "~/tools/OrcaSlicer.AppImage",
        os.path.join(_SCRIPT_DIR, "..", "tools", "OrcaSlicer.AppImage"),
    ]
    return candidates


def _profiles_dir_candidates():
    """Likely OrcaSlicer BBL profile-directory locations, best-first."""
    if sys.platform == "darwin":
        return [
            "/Applications/OrcaSlicer.app/Contents/Resources/profiles/BBL",
            "~/Applications/OrcaSlicer.app/Contents/Resources/profiles/BBL",
        ]
    if sys.platform == "win32":
        candidates = [
            os.path.join(
                os.environ.get("PROGRAMFILES", r"C:\Program Files"), "OrcaSlicer", "resources", "profiles", "BBL"
            ),
            os.path.join(
                os.environ.get("LOCALAPPDATA", os.path.join("~", "AppData", "Local")),
                "Programs",
                "OrcaSlicer",
                "resources",
                "profiles",
                "BBL",
            ),
        ]
        program_files_x86 = os.environ.get("PROGRAMFILES(X86)")
        if program_files_x86:
            candidates.append(os.path.join(program_files_x86, "OrcaSlicer", "resources", "profiles", "BBL"))
        return candidates
    return [
        "/usr/share/OrcaSlicer/resources/profiles/BBL",
        "/opt/OrcaSlicer/resources/profiles/BBL",
        # Flatpak profile-directory paths below are INFERRED from the standard
        # flatpak app-tree layout and have NOT been verified against a real
        # Flathub OrcaSlicer install.  They are additive and harmless if wrong
        # (non-existent candidates are skipped).  Current id listed first,
        # legacy id kept for pre-rename installs.  OrcaSlicer's manifest at
        # v2.5.2 installs to share/OrcaSlicer/profiles instead; that path is
        # deliberately not added until a Flatpak slice has been run, because
        # detecting the profiles would make `preflight` pass on an install the
        # sandbox may not let plate slice with.
        "/var/lib/flatpak/app/com.orcaslicer.OrcaSlicer/current/active/files/share/OrcaSlicer/resources/profiles/BBL",
        "~/.local/share/flatpak/app/com.orcaslicer.OrcaSlicer/current/active/files/share/OrcaSlicer/resources/profiles/BBL",
        "/var/lib/flatpak/app/io.github.softfever.OrcaSlicer/current/active/files/share/OrcaSlicer/resources/profiles/BBL",
        "~/.local/share/flatpak/app/io.github.softfever.OrcaSlicer/current/active/files/share/OrcaSlicer/resources/profiles/BBL",
        "~/tools/squashfs-root/resources/profiles/BBL",
        os.path.join(_SCRIPT_DIR, "..", "tools", "squashfs-root", "resources", "profiles", "BBL"),
    ]


def _default_orca_path():
    """Return the platform-native default OrcaSlicer binary path."""
    return _first_existing_path(_orca_binary_candidates())


def _default_profiles_path():
    """Return the platform-native default OrcaSlicer profiles directory."""
    return _first_existing_path(_profiles_dir_candidates())


def detect_orca_slicer():
    """Return the first OrcaSlicer binary that actually exists, or None.

    Unlike :func:`_default_orca_path` this never falls back to a non-existent
    first candidate, so a truthy result is a real, actionable path to suggest.
    """
    from bambu_cli.paths import expand_path as _expand_path

    for path in _orca_binary_candidates():
        if path and os.path.exists(_expand_path(path)):
            return _expand_path(path)
    return None


def detect_profiles_dir():
    """Return the first OrcaSlicer BBL profiles directory that exists, or None."""
    from bambu_cli.paths import expand_path as _expand_path

    for path in _profiles_dir_candidates():
        if path and os.path.isdir(_expand_path(path)):
            return _expand_path(path)
    return None


ORCA_RELEASES_URL = "https://github.com/OrcaSlicer/OrcaSlicer/releases"

# Fastest one-liner per platform, so a stuck user (or agent) gets a runnable
# command instead of a "go find a download page" dead end.
_ORCA_INSTALL_COMMANDS = {
    "win32": "winget install --id SoftFever.OrcaSlicer",
    "darwin": "brew install --cask orcaslicer",
}

# Linux has no one-line install that plate has ever sliced with. The Flatpak
# was never run, and OrcaSlicer's own manifest gives two reasons to expect it
# to fail: it installs the profiles at share/OrcaSlicer/profiles (not the
# .../resources/profiles this module probes), and its sandbox is granted the
# home folder but not the temp folder plate writes its settings files to. The
# extracted AppImage is the route that is tested, and this layout is on the
# auto-detection list above.
ORCA_APPIMAGE_PATH = "~/tools/OrcaSlicer.AppImage"
ORCA_APPIMAGE_EXTRACT_COMMAND = "cd ~/tools && chmod +x OrcaSlicer.AppImage && ./OrcaSlicer.AppImage --appimage-extract"


def orca_install_lines():
    """Return the shortest tested way to install OrcaSlicer here, one line per step."""
    command = _ORCA_INSTALL_COMMANDS.get(sys.platform)
    if command:
        return (command,)
    return (
        f"Download the Linux AppImage from {ORCA_RELEASES_URL}",
        f"and save it as {ORCA_APPIMAGE_PATH}, then extract it:",
        f"  {ORCA_APPIMAGE_EXTRACT_COMMAND}",
    )


def orca_install_hint():
    """Return a one-line, platform-appropriate 'how to install OrcaSlicer' hint.

    Both `slice` and `preflight` append this when no OrcaSlicer exists anywhere
    on the machine — at that point suggesting a config edit is useless, because
    there is nothing to point the config at.
    """
    command = _ORCA_INSTALL_COMMANDS.get(sys.platform)
    if command:
        return f"Install it with `{command}` (or download from {ORCA_RELEASES_URL}), then run `plate setup`."
    return (
        f"Download the Linux AppImage from {ORCA_RELEASES_URL}, save it as {ORCA_APPIMAGE_PATH} "
        f"and extract it with `{ORCA_APPIMAGE_EXTRACT_COMMAND}`, then run `plate setup`."
    )


_DEFAULT_ORCA = _default_orca_path()
_DEFAULT_PROFILES = _default_profiles_path()
DEFAULT_PRINTER_IP = "0.0.0.0"
DEFAULT_SERIAL = "UNKNOWN"
DEFAULT_MQTT_PORT = 8883
DEFAULT_NOZZLE_SIZE = "0.4"
DEFAULT_CAMERA_IMAGE = "bambu_p1_streamer"
DEFAULT_CAMERA_CONTAINER_NAME = "bambu_camera"
# Bind the camera streamer's published port to loopback by default so the
# printer feed (the streamer's HTTP endpoint has no auth) is not exposed to the
# whole LAN. Users who deliberately want LAN access can set camera_port to
# "0.0.0.0:1985:1984". Form is docker's [HOST:]HOSTPORT:CONTAINERPORT.
DEFAULT_CAMERA_PORT = "127.0.0.1:1985:1984"


# Derived from the one table of printers so a model is added in one place.
MODEL_MAPPING = {
    key: {"token": model.token, "full_name": model.full_name} for key, model in _printer_models.PRINTER_MODELS.items()
}


def resolve_printer_model(raw):
    """Map a configured model name to a ``MODEL_MAPPING`` key, or ``None``.

    Never guesses: anything that is not a supported model or a known alias of
    one returns ``None``, and callers refuse to slice rather than pick a
    profile for a different printer.
    """
    model = _printer_models.resolve_model(raw)
    return model.key if model else None


def supported_models_text():
    """``"P1P, P1S, ..."`` for error messages."""
    return _printer_models.supported_models_text()


def apply_config(cfg, printer_name=None):
    """Apply a configuration dictionary to the runtime state.

    The dict is resolved for the active printer profile (if ``printers`` is
    present), parsed once into a typed :class:`bambu_cli.context.Settings`
    (the canonical parse), and installed on a fresh
    :class:`bambu_cli.context.RuntimeContext` as the process-wide source of
    truth. Request-scoped flags (simulation/json_mode) already on the current
    context are preserved.
    """
    from bambu_cli.context import RuntimeContext, Settings, get_current, set_current

    if not cfg and not (isinstance(printer_name, str) and printer_name.strip()):
        return
    effective_cfg, active_printer = resolve_printer_config(cfg, printer_name=printer_name)
    raw_fp = effective_cfg.get("cert_fingerprint")
    if raw_fp is not None and not isinstance(raw_fp, str):
        raise ConfigError(f"config 'cert_fingerprint' must be a string, not {type(raw_fp).__name__}")
    settings = Settings.from_config(effective_cfg, printer_name=active_printer)
    if settings.insecure_tls:
        logger.warning(
            "🚨 SECURITY WARNING: 'insecure_tls' is enabled! TLS certificate validation is DISABLED for all connections. Your network traffic is vulnerable to MITM attacks."
        )
    prev = get_current()
    set_current(
        RuntimeContext(
            settings=settings,
            config=effective_cfg,
            raw_config=dict(cfg),
            printer_name=active_printer,
            simulation=prev.simulation,
            json_mode=prev.json_mode,
            config_path=prev.config_path,
        )
    )


_INLINE_ACCESS_CODE_WARNED = False

INLINE_ACCESS_CODE_DEPRECATION_MESSAGE = (
    "config.json contains an inline access_code; move it to an access_code_file "
    "(run: plate setup --migrate-access-code or edit config). "
    "Inline support will be removed in a future release."
)


def _warn_inline_access_code_once():
    """Emit a one-time-per-process stderr warning about inline access_code use.

    Never logs the access code value itself; deduplicated via a module-level flag.
    """
    global _INLINE_ACCESS_CODE_WARNED
    if _INLINE_ACCESS_CODE_WARNED:
        return
    _INLINE_ACCESS_CODE_WARNED = True
    logger.warning(INLINE_ACCESS_CODE_DEPRECATION_MESSAGE)


def _enforce_secret_file_permissions(path, display):
    """Best-effort: warn and tighten a secret-bearing file to 0600 on POSIX.

    Mirrors the config.json enforcement in :func:`load_config`. Never raises —
    permission hygiene must not block reading an otherwise-valid secret, and the
    file may not exist yet (callers handle that separately).
    """
    if sys.platform == "win32":
        return
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return
    if not mode & 0o077:
        return
    logger.warning(
        f"⚠️  Access code file '{display}' has insecure, group/world-readable permissions! "
        "Restricting access: run 'chmod 600' on this file."
    )
    try:
        os.chmod(path, 0o600)
        logger.info(f"🔒 Automatically enforced 0600 permissions on {display}")
    except OSError as exc:
        logger.warning(f"Could not tighten permissions on {display}: {exc}")


def resolve_access_code_path(raw, config_path=None):
    """The absolute path of an ``access_code_file`` value.

    A relative path is looked up next to config.json, never in the current
    directory, so a command gives the same answer from every directory and the
    secret file stays beside the config that names it.
    """
    from bambu_cli.paths import expand_path as _expand_path

    expanded = _expand_path(raw)
    if os.path.isabs(expanded):
        return expanded
    base = os.path.dirname(os.path.abspath(_expand_path(config_path or CONFIG_PATH)))
    return os.path.join(base, expanded)


def access_code_cwd_hint(raw, config_path=None):
    """A hint when a relative ``access_code_file`` exists only in the current directory, else ``None``."""
    from bambu_cli.paths import expand_path as _expand_path

    expanded = _expand_path(raw)
    if os.path.isabs(expanded):
        return None
    resolved = resolve_access_code_path(raw, config_path)
    if os.path.exists(resolved) or not os.path.exists(expanded):
        return None
    return (
        f"access_code_file {raw!r} is relative, so it is looked up next to config.json "
        f"({os.path.dirname(resolved)}), but a file with that name exists in the current directory. "
        "Move it next to config.json or set access_code_file to its full path."
    )


def load_access_code():
    from bambu_cli.constants import EXIT_CONFIG_ERROR
    from bambu_cli.context import current_config
    from bambu_cli.paths import display_path as _display_path
    from bambu_cli.paths import exception_for_message as _exception_for_message

    cfg = current_config()
    # Precedence: when BOTH keys are present, the FILE wins. The migration story
    # is file-wins (setup --migrate-access-code moves the inline value out); the
    # old inline-wins precedence meant a user who rotated the code in the file
    # kept authenticating with a stale inline copy, silently. Warn loudly so the
    # conflict is visible, then defer to the file branch below.
    # A non-string access_code_file (null, a number) counts as not set.
    code_file = cfg.get("access_code_file") if isinstance(cfg.get("access_code_file"), str) else None
    if "access_code" in cfg and not code_file:
        _warn_inline_access_code_once()
        if not isinstance(cfg["access_code"], str):
            # str(None) is "None", which would be sent to the printer as the password.
            logger.error(f"config 'access_code' must be a string, not {type(cfg['access_code']).__name__}.")
            abort("", exit_code=EXIT_CONFIG_ERROR)
        access_code = cfg["access_code"].strip()
        problem = _access_code_value_problem(access_code)
        if problem:
            logger.error(problem)
            abort("", exit_code=EXIT_CONFIG_ERROR)
        return access_code
    if code_file is not None:
        if "access_code" in cfg:
            logger.warning(
                "⚠️  config.json has BOTH an inline access_code and an access_code_file; "
                "using the file and ignoring the stale inline value "
                "(run: plate setup --migrate-access-code to remove the inline key)."
            )
        if not code_file.strip():
            logger.error("access_code_file must be a non-empty path string.")
            abort("", exit_code=EXIT_CONFIG_ERROR)
        path = resolve_access_code_path(code_file)
        hint = access_code_cwd_hint(code_file)
        if hint:
            logger.error(hint)
            abort("", exit_code=EXIT_CONFIG_ERROR)
        _enforce_secret_file_permissions(path, _display_path(path))
        try:
            # utf-8-sig: a hand-created secret file may carry a BOM that .strip()
            # would not remove, silently corrupting the access code.
            with open(path, encoding="utf-8-sig") as f:
                access_code = f.read().strip()
        except FileNotFoundError:
            logger.error(f"Access code file not found: {_display_path(path)}")
            abort("", exit_code=EXIT_CONFIG_ERROR)
        except OSError as exc:
            logger.error(f"Access code file could not be read: {_exception_for_message(exc)}")
            abort("", exit_code=EXIT_CONFIG_ERROR)
        problem = _access_code_value_problem(access_code)
        if problem:
            logger.error(problem)
            abort("", exit_code=EXIT_CONFIG_ERROR)
        return access_code
    logger.error("No 'access_code' or 'access_code_file' in config.json")
    abort("", exit_code=EXIT_CONFIG_ERROR)


def _access_code_value_problem(value):
    normalized = str(value or "").strip().upper()
    if (
        not normalized
        or normalized in {"ACCESS_CODE", "YOUR_ACCESS_CODE", "USER_PROVIDED_ACCESS_CODE"}
        or normalized.startswith("YOUR_")
    ):
        return "Config must contain a real access_code or access_code_file."
    return None


def load_username():
    """Return the MQTT username from config, defaulting to 'bblp'."""
    from bambu_cli.context import current_settings

    return current_settings().username


def _expected_fingerprint():
    """Return the normalized (lowercase, separator-free) pinned SHA-256, or None."""
    from bambu_cli.context import current_config
    from bambu_cli.tlspin import normalize_fingerprint

    return normalize_fingerprint(current_config().get("cert_fingerprint"))


def fingerprint_sha256(der_cert):
    """Hex SHA-256 of a DER-encoded certificate, or None if no cert."""
    from bambu_cli.tlspin import fingerprint_sha256 as _fp

    return _fp(der_cert)


TIMEOUT_CONFIG_KEYS = ("network_timeout", "slicer_timeout", "command_timeout", "upload_timeout")


def config_timeout_problem(value):
    """Why ``value`` is not a usable timeout (positive, finite seconds), or None."""
    import math

    from bambu_cli.constants import MAX_TIMEOUT_SECONDS

    if isinstance(value, bool):
        return f"{value!r} is not a number of seconds"
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return f"{value!r} is not a number of seconds"
    if not math.isfinite(seconds) or seconds <= 0:
        return f"{value!r} must be a positive number of seconds"
    if seconds > MAX_TIMEOUT_SECONDS:
        return f"{value!r} is above the {MAX_TIMEOUT_SECONDS}-second limit"
    return None


def _timeout_from(args, key, default):
    """Resolve a timeout from CLI args, then config, then the default.

    CLI flags are validated by argparse (``positive_seconds``). A bad config
    value is not fatal here -- this runs before any command handler, where an
    exception would surface as a traceback -- so it warns and uses the default;
    ``config validate`` reports it as an error.
    """
    from bambu_cli.argutils import namespace_get as _namespace_get
    from bambu_cli.context import current_config

    if args:
        val = _namespace_get(args, key)
        if val is not None:
            return float(val)
    cfg = current_config()
    if cfg:
        val = cfg.get(key)
        if val is not None:
            problem = config_timeout_problem(val)
            if problem is None:
                return float(val)
            logger.warning(f"⚠️  Ignoring config '{key}': {problem}. Using the default of {default:g}s.")
    return default


def get_network_timeout(args=None):
    from bambu_cli.constants import DEFAULT_NETWORK_TIMEOUT

    return _timeout_from(args, "network_timeout", DEFAULT_NETWORK_TIMEOUT)


def get_slicer_timeout(args=None):
    from bambu_cli.constants import SLICER_TIMEOUT

    return _timeout_from(args, "slicer_timeout", SLICER_TIMEOUT)


def get_command_timeout(args=None):
    from bambu_cli.constants import COMMAND_TIMEOUT

    return _timeout_from(args, "command_timeout", COMMAND_TIMEOUT)


def get_upload_timeout(args=None):
    from bambu_cli.constants import UPLOAD_TIMEOUT

    return _timeout_from(args, "upload_timeout", UPLOAD_TIMEOUT)
