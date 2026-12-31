"""Shared setup helpers: config path, secure writes, prompts, config building."""

import errno
import getpass
import json
import os
import re
import shutil
import sys
import tempfile
import time
from typing import Any, NoReturn

from bambu_cli import config as _config_mod
from bambu_cli.config import CONFIG_PATH
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR, EXIT_FILE_ERROR
from bambu_cli.errors import abort
from bambu_cli.logging_utils import logger
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import _secure_makedirs, emit_json_error

_ORIG_COMMON_CONFIG_PATH = CONFIG_PATH


def _config_path():
    """Return the active config path (patch ``CONFIG_PATH`` or this helper in tests)."""
    if CONFIG_PATH != _ORIG_COMMON_CONFIG_PATH:
        return CONFIG_PATH
    return _config_mod.CONFIG_PATH


def _normalize_model(model, default=None):
    """Return the ``MODEL_MAPPING`` key for ``model`` (or ``default`` when blank).

    Raises ``ValueError`` for anything unrecognised. It used to warn and return
    "P1P", which then sliced 256 mm-bed G-code for whatever printer it was.
    """
    from bambu_cli.config import resolve_printer_model, supported_models_text

    raw = model if (model is not None and str(model).strip()) else default
    if raw is None or not str(raw).strip():
        raise ValueError(f"Printer model is required. Supported models: {supported_models_text()}.")
    resolved = resolve_printer_model(str(raw))
    if resolved is None:
        raise ValueError(
            f"Unknown printer model '{str(raw).strip()}'. Supported models: {supported_models_text()} "
            '("A1 mini", "X1 Carbon" and "H2D Pro" are accepted too).'
        )
    return resolved


_VALID_NOZZLES = ("0.2", "0.4", "0.6", "0.8")


def _normalize_nozzle(nozzle, default="0.4", *, strict=False):
    raw = str(nozzle).strip() if nozzle is not None else ""
    if not raw:
        return default
    if raw not in _VALID_NOZZLES:
        if strict:
            raise ValueError(f"Invalid nozzle size '{display_safe(raw)}'. Enter one of: {', '.join(_VALID_NOZZLES)}.")
        logger.warning("⚠️  Standard nozzle size should be one of 0.2, 0.4, 0.6, or 0.8. Using standard '0.4'.")
        return "0.4"
    return raw


# The one place setup reads a printer's TLS certificate. Tests install a fake with
# ``set_fingerprint_probe`` so no setup test ever opens a connection.
_fingerprint_probe: Any = None

#: Non-interactive setup waits this long at most for the printer's certificate.
FINGERPRINT_CAPTURE_TIMEOUT_S = 3.0


def set_fingerprint_probe(probe):
    """Install (or, with ``None``, clear) ``probe(host, port, timeout) -> sha256 hex``."""
    global _fingerprint_probe
    _fingerprint_probe = probe


def capture_cert_fingerprint(host, port=8883, *, timeout=5):
    """Read the printer's TLS certificate fingerprint (SHA-256 hex) through the installed probe."""
    probe = _fingerprint_probe
    if probe is None:
        from bambu_cli.protocols.mqtt import probe_cert_fingerprint as probe
    return probe(host, port, timeout=timeout)


def short_fingerprint(fingerprint):
    """``ab12cd34…ef56ab78`` for a long fingerprint."""
    text = str(fingerprint or "")
    return f"{text[:8]}…{text[-8:]}" if len(text) > 20 else text


def announce_fingerprint(fingerprint, *, captured, log=None):
    """Show a pinned fingerprint (short form, then full) so the user can check it."""
    out = log if log is not None else logger
    verb = "Pinned the printer's TLS certificate" if captured else "TLS certificate pin"
    out.info(f"🔒 {verb}: {short_fingerprint(fingerprint)}")
    out.info(f"   Full SHA-256: {fingerprint}")
    if captured:
        out.info(
            "   Saved on first use to detect unexpected network changes: later connections must present "
            "this certificate. If the printer is reset or updated, run plate setup again."
        )


def _atomic_secure_write(path, text, *, backup=False):
    """Write ``text`` to ``path`` atomically at mode 0600.

    A crash mid-write must never leave a truncated file: write a sibling temp file,
    fsync it, optionally back up the previous file, then os.replace (atomic on POSIX
    and for same-volume renames on Windows).

    ``tempfile.mkstemp`` creates the temp file with O_EXCL and honours the process umask,
    so on a standard POSIX system it opens as 0600 from the outset — there is no window
    where the file is world-readable. The explicit ``os.chmod(tmp_path, 0o600)`` below is
    belt-and-braces for exotic umask/ACL setups. On Windows POSIX modes are not enforced,
    which is why every chmod is best-effort rather than load-bearing.

    ``backup=True`` copies the existing file to ``<path>.bak`` before replacing it.
    Use only for config.json; do **not** pass ``backup=True`` for secret files (access
    code) because a second copy of the credential on disk is a worse tradeoff than the
    recovery convenience.

    One environment defeats the rename: when the target directory is behind a
    filesystem-virtualization boundary (Windows MSIX/AppContainer redirection of
    ``%APPDATA%``, some sandboxes), ``os.replace`` reports ``EXDEV`` /
    ``ERROR_NOT_SAME_DEVICE`` even though both paths are in the *same* directory. There
    the atomic write cannot succeed at all, so rather than fail every config and
    access-code write we fall back to writing the target in place. That fallback is
    **not** crash-safe — see :func:`_write_in_place` — so it is taken only for that
    specific errno and it warns.
    """
    expanded = _expand_path(path)
    if os.path.islink(expanded):
        # Write through a link to the file it points at, so the link survives and
        # the temp file lands on the target's own filesystem. Replacing the link
        # itself would turn a symlinked config or secret into a plain file.
        expanded = os.path.realpath(expanded)
    directory = os.path.dirname(expanded)
    if directory:
        _secure_makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(expanded) + ".", suffix=".tmp", dir=directory or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        if backup and os.path.exists(expanded):
            bak = expanded + ".bak"
            try:
                shutil.copy2(expanded, bak)
                os.chmod(bak, 0o600)
            except OSError:
                pass
        try:
            os.replace(tmp_path, expanded)
        except OSError as exc:
            if not _is_cross_device_error(exc):
                raise
            logger.warning(
                f"⚠️  Atomic replace is unavailable for {_display_path(expanded)} "
                "(the directory is redirected across a filesystem boundary); writing in "
                "place instead. An interrupted write could leave this file incomplete."
            )
            _write_in_place(expanded, text)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:
        os.chmod(expanded, 0o600)
    except OSError:
        pass


def _is_cross_device_error(exc):
    """True when an OSError is a cross-device rename refusal.

    Windows raises ``ERROR_NOT_SAME_DEVICE`` (winerror 17) for a redirected directory;
    POSIX uses ``EXDEV``. Python maps winerror 17 to ``errno.EXDEV`` inconsistently
    across versions, so check both.
    """
    if getattr(exc, "errno", None) == errno.EXDEV:
        return True
    return getattr(exc, "winerror", None) == 17


def _write_in_place(expanded, text):
    """Write ``text`` straight to ``expanded`` at mode 0600, without a rename.

    Deliberately not crash-safe: it truncates the target before writing, so an
    interrupted write loses the previous contents. Used only where the atomic path is
    impossible. Writing directly (rather than copying the temp file over) avoids
    leaving a second copy of a secret on disk.
    """
    fd = os.open(expanded, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _secure_write_json(path, data, *, backup=True):
    # Serialize before touching the filesystem: an unserializable payload must leave the
    # existing file intact rather than truncating it half-way through json.dump.
    # backup=True keeps config.json.bak so a crash mid-write doesn't lose printer_ip/serial.
    # Pass backup=False when the *previous* config held a secret (e.g. migrating an inline
    # access_code out): copying it to config.json.bak would defeat the migration by leaving
    # a plaintext copy of the credential on disk. Callers doing that should also scrub any
    # pre-existing .bak via :func:`_scrub_config_backup`.
    _atomic_secure_write(path, json.dumps(data, indent=2), backup=backup)


def _strip_inline_secrets(data):
    """A copy of a config dict with every inline ``access_code`` removed (top level and profiles)."""
    cleaned = {key: value for key, value in data.items() if key != "access_code"}
    printers = cleaned.get("printers")
    if isinstance(printers, dict):
        cleaned["printers"] = {
            name: ({k: v for k, v in profile.items() if k != "access_code"} if isinstance(profile, dict) else profile)
            for name, profile in printers.items()
        }
    return cleaned


def _require_readable_config(path):
    """Stop when config.json exists but cannot be opened, so setup never replaces what it cannot see."""
    expanded = _expand_path(path)
    try:
        with open(expanded, "rb"):
            return
    except FileNotFoundError:
        return
    except OSError as exc:
        abort(
            f"{_display_path(str(path))} exists but could not be read ({exc.strerror or type(exc).__name__}), so "
            "nothing was changed. Fix its owner or permissions, or move it away, then run setup again.",
            exit_code=EXIT_CONFIG_ERROR,
            failed_step="config",
        )


def _backup_existing_config(path, new_data=None):
    """Save a dated copy (mode 0600) of the config on disk before it is replaced.

    Made when the file cannot be parsed, or when it parses and differs from
    ``new_data``. A readable config is saved without its inline access codes, so
    the copy never keeps a plaintext secret that a migration is moving out. A file
    that cannot be parsed is copied as it is, because there is no way to tell what
    it holds: that copy may include the access code.

    Returns ``(backup_path, parsed)`` or ``None`` when nothing needed saving.
    """
    expanded = os.path.realpath(_expand_path(path))
    try:
        with open(expanded, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if not raw.strip():
        return None
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        parsed = None
    if isinstance(parsed, dict):
        if new_data is not None and parsed == new_data:
            return None
        content = json.dumps(_strip_inline_secrets(parsed), indent=2).encode("utf-8")
    else:
        parsed = None
        content = raw
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = f"{expanded}.bak-{stamp}"
    counter = 1
    while True:
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            counter += 1
            candidate = f"{expanded}.bak-{stamp}-{counter}"
        except OSError:
            return None
    with os.fdopen(fd, "wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(candidate, 0o600)
    except OSError:
        pass
    return candidate, parsed


def _announce_config_backup(saved):
    """Tell the user where the previous config was saved; returns the display path or ``None``."""
    if not saved:
        return None
    backup_path, parsed = saved
    shown = _display_path(backup_path)
    if parsed is None:
        logger.warning(
            f"⚠️  The existing config could not be read, so setup replaced it. A copy is saved at {shown} "
            "(mode 0600; it may hold your access code)."
        )
    else:
        logger.info(f"   Saved a copy of the previous config at {shown} (inline access codes are left out).")
    return shown


def _scrub_config_backup(path):
    """Best-effort remove a ``<config>.bak`` left by an earlier backup=True write.

    A prior ``_secure_write_json`` (or a still-present pre-migration backup) may
    hold a plaintext copy of a secret we are moving out of config.json. Deleting
    the stale ``.bak`` is the least-surprising outcome: config.json.bak exists
    only as crash-recovery scaffolding, and keeping a plaintext credential in it
    would defeat the migration. Never raises — a missing or unremovable .bak must
    not fail the migration that already succeeded.
    """
    bak = _expand_path(path) + ".bak"
    try:
        os.unlink(bak)
    except OSError:
        pass


def _secure_write_text(path, text):
    # backup=False: a second copy of the printer access code on disk is a worse tradeoff
    # than the recovery convenience (lost codes can be re-read from the printer).
    _atomic_secure_write(path, text, backup=False)


def _default_access_code_file_path(printer_name=None):
    """Store guided-setup secrets next to config.json instead of inside it."""
    from bambu_cli.config import sanitize_profile_filename

    filename = f"access_code_{sanitize_profile_filename(printer_name)}" if printer_name else "access_code"
    config_dir = os.path.dirname(_expand_path(_config_path()))
    if config_dir:
        return os.path.join(config_dir, filename)
    return os.path.abspath(f"bambu_{filename}")


def _prompt_text(prompt, args=None):  # pragma: no cover -- interactive prompt
    if args and getattr(args, "json", False):
        emit_json_error(
            args,
            "setup",
            EXIT_CONFIG_ERROR,
            "Interactive prompt required, but json mode is active",
            failed_step="validate",
        )
    try:
        print(prompt, end="", file=sys.stderr, flush=True)
        return input().strip()
    except EOFError:
        print("\nInput cancelled.", file=sys.stderr)
        abort("", exit_code=EXIT_COMMAND_ERROR)


def _prompt_secret(prompt, args=None):  # pragma: no cover -- interactive secret
    if args and getattr(args, "json", False):
        emit_json_error(
            args,
            "setup",
            EXIT_CONFIG_ERROR,
            "Interactive prompt required, but json mode is active",
            failed_step="validate",
        )
    try:
        return getpass.getpass(prompt)
    except EOFError:
        print("\nInput cancelled.", file=sys.stderr)
        abort("", exit_code=EXIT_COMMAND_ERROR)


def _format_prompt_with_default(prompt, default=None):
    """Append a ``[default: ...]`` hint to ``prompt`` when ``default`` is provided."""
    has_default = default is not None and str(default).strip() != ""
    if prompt.endswith(": "):
        base = prompt[:-2]
        return f"{base} [default: {default}]: " if has_default else prompt
    return f"{prompt} [default: {default}]: " if has_default else f"{prompt}: "


def _prompt_validated(
    prompt,
    validator,
    args=None,
    *,
    default=None,
    max_attempts=3,
    exit_code=EXIT_CONFIG_ERROR,
    exhausted_message=None,
    prompt_fn=None,
    hint=None,
    log=None,
):
    """Prompt for input and validate it, retrying up to ``max_attempts`` times.

    Shows an optional default value in the prompt text. When ``validator`` raises
    ``ValueError``, prints the error and recovery guidance before re-prompting.
    Aborts with ``exit_code`` once all attempts are exhausted.
    """
    ask = prompt_fn or _prompt_text
    active_logger = log or logger
    full_prompt = _format_prompt_with_default(prompt, default=default)
    for attempt in range(max_attempts):
        raw = ask(full_prompt, args)
        cleaned = str(raw or "").strip()
        candidate = cleaned if cleaned else (str(default) if default is not None else "")
        try:
            return validator(candidate)
        except ValueError as exc:
            active_logger.error(str(exc))
            remaining = max_attempts - attempt - 1
            if remaining > 0:
                suffix = f"({remaining} {'attempt' if remaining == 1 else 'attempts'} remaining)"
                if hint:
                    active_logger.info(f"   {hint} {suffix}")
                else:
                    active_logger.info(f"   Please try again {suffix}.")
    active_logger.error(exhausted_message or "Too many invalid attempts; setup was not saved.")
    abort("", exit_code=exit_code)


def _prompt_access_code_file_path(args=None, printer_name=None, *, default_path=None, prompt_fn=None, log=None):
    """Return a secret-file path for guided setup, or None if the user explicitly confirms inline storage."""
    ask = prompt_fn or _prompt_text
    active_logger = log or logger
    target_path = default_path or _default_access_code_file_path(printer_name=printer_name)

    def _validate_yes_no(raw):
        choice = str(raw or "").strip().lower()
        if choice in ("", "y", "yes"):
            return True
        if choice in ("n", "no"):
            return False
        raise ValueError(f"Unrecognized choice '{display_safe(raw)}'. Enter 'y' or 'n'.")

    use_file = _prompt_validated(
        f"Store access code outside config.json at {target_path}? [Y/n]: ",
        _validate_yes_no,
        args,
        max_attempts=3,
        exit_code=EXIT_CONFIG_ERROR,
        exhausted_message="No valid storage choice entered; setup was not saved.",
        prompt_fn=ask,
        log=active_logger,
    )
    if use_file:
        return target_path

    active_logger.warning(
        "⚠️  Storing an inline access_code in config.json is deprecated and will be removed in a future release. "
        "Store it in an access_code_file instead (or migrate later with: plate setup --migrate-access-code)."
    )
    confirm = str(ask("Store the access code inline in config.json anyway? [y/N]: ", args) or "").strip().lower()
    if confirm in ("y", "yes"):
        return None
    active_logger.info(f"Storing access code in a separate file at {target_path}.")
    return target_path


def _build_setup_config(
    ip,
    serial,
    model,
    nozzle,
    access_code=None,
    access_code_file=None,
    orca_slicer=None,
    profiles_dir=None,
    cert_fingerprint=None,
    insecure_tls=False,
):
    serial_val = serial.strip().upper()
    if not re.match(r"^[A-Za-z0-9_-]+$", serial_val):
        raise ValueError(f"Invalid serial number: {serial_val}. Serial number must be alphanumeric.")
    config = {
        "printer_ip": ip,
        "serial": serial_val,
        "username": "bblp",
        "model": model,
        "nozzle": nozzle,
    }
    if orca_slicer:
        config["orca_slicer"] = orca_slicer
    if profiles_dir:
        config["profiles_dir"] = profiles_dir
    if access_code_file:
        config["access_code_file"] = access_code_file
    else:
        config["access_code"] = access_code
    if cert_fingerprint:
        config["cert_fingerprint"] = cert_fingerprint
    if insecure_tls:
        config["insecure_tls"] = True
    return config


# Keys the setup wizard owns. For these the freshly built config is authoritative,
# including *absence*: declining insecure_tls, or moving an inline access_code into
# an access_code_file, must REMOVE the stale key rather than preserve it. Every
# other key found on disk is kept (see _merge_with_existing).
_WIZARD_OWNED_KEYS = frozenset(
    {
        "printer_ip",
        "serial",
        "username",
        "model",
        "nozzle",
        "orca_slicer",
        "profiles_dir",
        "access_code",
        "access_code_file",
        "cert_fingerprint",
        "insecure_tls",
    }
)


def _identifies_other_printer(old, new):
    """True when ``new`` (the setup being written) names a different printer than ``old``.

    The serial decides. With no serial on one side, a different address does.
    The same serial at a new address is the same printer (a DHCP change).
    """
    old_serial = str(old.get("serial") or "").strip().upper()
    new_serial = str(new.get("serial") or "").strip().upper()
    if old_serial and new_serial:
        return old_serial != new_serial
    old_ip = str(old.get("printer_ip") or "").strip()
    new_ip = str(new.get("printer_ip") or "").strip()
    return bool(old_ip and new_ip and old_ip != new_ip)


def _printer_bound_keys():
    """Keys that describe one device (stream url, ports, container) and are not set by the wizard.

    ``camera_direct_only`` stays: it only restricts, so it is safe for any printer.
    """
    from bambu_cli.config import PRINTER_PROFILE_KEYS

    return PRINTER_PROFILE_KEYS - _WIZARD_OWNED_KEYS - {"camera_direct_only"}


def _drop_printer_bound(preserved, old, new, notes):
    """Remove printer-bound keys from ``preserved`` when ``new`` is another printer; record what was reset."""
    if not _identifies_other_printer(old, new):
        return preserved
    bound = _printer_bound_keys()
    reset = sorted(key for key in preserved if key in bound)
    if not reset:
        return preserved
    if notes is not None:
        notes.setdefault("reset_keys", [])
        notes["reset_keys"] = sorted(set(notes["reset_keys"]) | set(reset))
    logger.info(f"   This is a different printer, so these earlier settings were reset: {', '.join(reset)}")
    return {key: value for key, value in preserved.items() if key not in bound}


def _merge_with_existing(config, path=None, notes=None):
    """Carry over config keys the wizard does not manage.

    ``_build_setup_config`` builds a dict from scratch, so writing it verbatim
    silently dropped every hand-added key -- ``camera_port``, the ``*_timeout``
    values, and security opt-ins such as ``camera_direct_only``. Losing a security
    control because the user re-ran setup for an unrelated reason is the worst
    case: it still looks enabled in their config history and is not in effect.

    Only non-owned keys are carried over, so this cannot resurrect a secret or a
    downgrade the wizard just removed.
    """
    path = path or _config_path()
    try:
        # utf-8-sig, matching config.load_config: Windows editors prepend a BOM.
        with open(_expand_path(path), encoding="utf-8-sig") as f:
            existing = json.load(f)
    except FileNotFoundError:
        return dict(config)
    except (OSError, ValueError) as exc:
        logger.warning(
            f"⚠️  Could not read the existing config at {_display_path(str(path))} ({exc}); "
            "settings that setup does not manage could not be preserved."
        )
        return dict(config)
    if not isinstance(existing, dict):
        return dict(config)

    preserved = {key: value for key, value in existing.items() if key not in _WIZARD_OWNED_KEYS}
    preserved = _drop_printer_bound(preserved, existing, config, notes)
    merged = dict(config)
    # preserved excludes every owned key, so update() can never clobber a value
    # the wizard just decided.
    merged.update(preserved)
    if preserved:
        logger.info(f"   Kept existing settings that setup does not manage: {', '.join(sorted(preserved))}")
    return merged


def _existing_config_has_inline_secret_being_removed(path, new_config):
    """True when the on-disk config has an inline access_code that must not leak into .bak.

    Used to decide whether config.json.bak is safe to write: if the previous
    file held a plaintext ``access_code`` (at top level or inside any profile),
    copying it to config.json.bak would leave a plaintext copy of the secret on
    disk. Best-effort — an unreadable/absent existing config means "no secret
    to leak", so keep the normal crash-recovery backup.
    """
    from bambu_cli.config import config_has_inline_secret

    try:
        with open(_expand_path(path), encoding="utf-8-sig") as f:
            existing = json.load(f)
    except (OSError, ValueError):
        return False
    return config_has_inline_secret(existing)


def _merge_profile_with_existing(config, printer_name, path=None, notes=None):
    """Merge a newly built single-printer setup dict into a multi-printer config.json.

    Preserves shared top-level settings and all sibling profiles. If the
    existing config.json is in the legacy flat format, preserves the existing
    printer under ``printers["default"]`` so adding a named profile never
    overwrites existing credentials.
    """
    from bambu_cli.config import PRINTER_PROFILE_KEYS, is_multi_printer_config

    path = path or _config_path()
    existing = None
    try:
        with open(_expand_path(path), encoding="utf-8-sig") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            existing = loaded
    except FileNotFoundError:
        existing = None
    except (OSError, ValueError) as exc:
        logger.warning(
            f"⚠️  Could not read the existing config at {_display_path(str(path))} ({exc}); "
            "settings that setup does not manage could not be preserved."
        )
        existing = None

    profile_entry = {key: value for key, value in config.items() if key in PRINTER_PROFILE_KEYS}
    shared_updates = {key: value for key, value in config.items() if key not in PRINTER_PROFILE_KEYS}

    if existing is None:
        merged = dict(shared_updates)
        merged["default_printer"] = printer_name
        merged["printers"] = {printer_name: profile_entry}
        return merged

    if is_multi_printer_config(existing):
        merged = {key: value for key, value in existing.items() if key != "printers"}
        for key, value in shared_updates.items():
            if value is not None:
                merged[key] = value
        printers_raw = existing.get("printers")
        printers = dict(printers_raw) if isinstance(printers_raw, dict) else {}
        prev_profile = printers.get(printer_name)
        if isinstance(prev_profile, dict):
            preserved_profile = {k: v for k, v in prev_profile.items() if k not in _WIZARD_OWNED_KEYS}
            preserved_profile = _drop_printer_bound(preserved_profile, prev_profile, profile_entry, notes)
            new_profile = dict(profile_entry)
            new_profile.update(preserved_profile)
            printers[printer_name] = new_profile
        else:
            printers[printer_name] = profile_entry
        merged["printers"] = printers
        cur_default = merged.get("default_printer")
        if not isinstance(cur_default, str) or cur_default not in printers:
            merged["default_printer"] = printer_name
        return merged

    # Existing flat single-printer config: upgrade cleanly without losing it.
    existing_flat_profile = {key: value for key, value in existing.items() if key in PRINTER_PROFILE_KEYS}
    merged = {key: value for key, value in existing.items() if key not in PRINTER_PROFILE_KEYS}
    for key, value in shared_updates.items():
        if value is not None:
            merged[key] = value

    printers = {}
    has_existing_printer = bool(existing_flat_profile.get("printer_ip") or existing_flat_profile.get("serial"))
    if has_existing_printer and printer_name != "default":
        printers["default"] = existing_flat_profile
        printers[printer_name] = profile_entry
        merged["default_printer"] = "default"
    else:
        preserved_profile = {k: v for k, v in existing_flat_profile.items() if k not in _WIZARD_OWNED_KEYS}
        preserved_profile = _drop_printer_bound(preserved_profile, existing_flat_profile, profile_entry, notes)
        new_profile = dict(profile_entry)
        new_profile.update(preserved_profile)
        printers[printer_name] = new_profile
        merged["default_printer"] = printer_name
    merged["printers"] = printers
    return merged


def _write_setup_config(config, access_code_file_secret=None, *, printer_name=None):
    from bambu_cli.config import config_has_inline_secret, is_multi_printer_config

    config_path = _config_path()
    _require_readable_config(config_path)
    if access_code_file_secret is not None:
        _secure_write_text(
            _config_mod.resolve_access_code_path(config["access_code_file"], config_path),
            access_code_file_secret.rstrip("\n") + "\n",
        )

    target_profile = printer_name
    if target_profile is None:
        try:
            with open(_expand_path(config_path), encoding="utf-8-sig") as f:
                on_disk = json.load(f)
        except (OSError, ValueError):
            on_disk = None
        if is_multi_printer_config(on_disk):
            printers = on_disk.get("printers") if isinstance(on_disk.get("printers"), dict) else {}
            default_name = on_disk.get("default_printer")
            if isinstance(default_name, str) and default_name in printers:
                target_profile = default_name
            elif len(printers) == 1:
                target_profile = next(iter(printers))
            else:
                target_profile = "default"

    notes: dict[str, Any] = {}
    if target_profile is not None:
        final_config = _merge_profile_with_existing(config, target_profile, path=config_path, notes=notes)
    else:
        final_config = _merge_with_existing(config, notes=notes)

    # Never copy plaintext inline secrets into config.json.bak.
    keep_backup = not (
        _existing_config_has_inline_secret_being_removed(config_path, final_config)
        or config_has_inline_secret(final_config)
    )
    # A dated copy of whatever is being replaced (unreadable or different), made
    # before the write so a failed or unwanted setup never loses the old file.
    config_backup = _announce_config_backup(_backup_existing_config(config_path, final_config))
    _secure_write_json(config_path, final_config, backup=keep_backup)
    if not keep_backup:
        _scrub_config_backup(config_path)
    if sys.platform == "win32":
        logger.warning(
            "   ⚠️  On Windows, file mode 0600 is ignored. Consider storing the "
            "access code in a separate `access_code_file` protected via NTFS ACLs."
        )
    if target_profile is not None:
        logger.info(f"\n✅ Saved printer profile '{target_profile}' to {_display_path(_config_path())}")
    else:
        logger.info(f"\n✅ Config saved to {_display_path(_config_path())}")
    if target_profile is not None and target_profile != "default":
        logger.info(f"Run 'plate doctor --printer {target_profile}' to verify setup.")
    else:
        logger.info("Run 'plate doctor' to verify setup.")
    return {
        "config_path": _display_path(_config_path()),
        "access_code_file": _display_path(config.get("access_code_file")),
        "printer": target_profile,
        "config_backup": config_backup,
        "reset_keys": notes.get("reset_keys"),
    }


def _setup_summary(config, *, printer_name=None, written=None, fingerprint=None):
    from bambu_cli.contracts import Setup

    access_code_file = config.get("access_code_file")
    return Setup(
        status="configured",
        command="setup",
        config_path=_display_path(_config_path()),
        printer_ip_configured=bool(config.get("printer_ip")),
        serial_configured=bool(config.get("serial")),
        access_code_storage="file" if access_code_file else "inline",
        model=config.get("model"),
        nozzle=config.get("nozzle"),
        orca_slicer_configured=bool(config.get("orca_slicer")),
        profiles_dir_configured=bool(config.get("profiles_dir")),
        cert_fingerprint_configured=bool(config.get("cert_fingerprint")),
        insecure_tls=bool(config.get("insecure_tls", False)),
        access_code_file=_display_path(access_code_file) if access_code_file else None,
        printer=printer_name,
        config_backup=(written or {}).get("config_backup"),
        reset_keys=(written or {}).get("reset_keys"),
        cert_fingerprint=(fingerprint or {}).get("fingerprint"),
        cert_fingerprint_source=(fingerprint or {}).get("source"),
        warnings=(fingerprint or {}).get("warnings") or None,
    ).to_payload()


def _setup_path_details(**paths):
    return {key: _display_path(value) for key, value in paths.items()}


def _setup_json_error(args, message, **extra) -> NoReturn:
    emit_json_error(args, "setup", EXIT_CONFIG_ERROR, message, failed_step="validate", **extra)


def _setup_file_error(args, message, **extra) -> NoReturn:
    emit_json_error(args, "setup", EXIT_FILE_ERROR, message, failed_step="write", **extra)


def _validate_setup_access_code_file(args, access_code_file):
    """Validate access-code file path before setup writes or records it."""
    if not access_code_file:
        return None
    expanded = _config_mod.resolve_access_code_path(access_code_file, _config_path())
    if _expand_path(access_code_file).startswith("-"):
        message = f"Invalid access-code file path: {_display_path(expanded)}"
        logger.error(message)
        _setup_json_error(args, message, **_setup_path_details(access_code_file=expanded))
    if os.path.abspath(expanded) == os.path.abspath(_expand_path(_config_path())):
        message = "access_code_file must be separate from config.json."
        logger.error(message)
        _setup_json_error(
            args,
            message,
            **_setup_path_details(access_code_file=expanded, config_path=_config_path()),
        )
    if os.path.isdir(expanded):
        message = f"Access code file path is a directory, not a file: {_display_path(expanded)}"
        logger.error(message)
        _setup_json_error(args, message, **_setup_path_details(access_code_file=expanded))
    return expanded


def _looks_like_placeholder(value, placeholders):
    normalized = str(value or "").strip().upper()
    return not normalized or normalized in placeholders or normalized.startswith("YOUR_")
