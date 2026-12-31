"""Migrate an inline access_code from config.json into a separate secret file."""

import os

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.config import access_code_cwd_hint, resolve_access_code_path
from bambu_cli.constants import EXIT_CONFIG_ERROR
from bambu_cli.errors import abort
from bambu_cli.logging_utils import logger
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.setup_cmd.common import (
    _announce_config_backup,
    _backup_existing_config,
    _config_path,
    _default_access_code_file_path,
    _scrub_config_backup,
    _secure_write_json,
    _secure_write_text,
    _setup_json_error,
)
from bambu_cli.utils import emit_json


def _secure_write_json_no_secret_backup(path, config):
    """Write config.json for a migration WITHOUT leaving a plaintext-secret .bak.

    The pre-migration config.json contains the inline access_code we are moving
    out; ``_secure_write_json``'s default backup=True would copy that plaintext
    secret to config.json.bak and defeat the whole migration. Write with
    backup=False and scrub any stale .bak from an earlier run.

    A dated copy of the previous config is still saved first, with its inline
    access codes left out, so nothing but the secret is lost. Returns the
    display path of that copy, or ``None``.
    """
    saved = _backup_existing_config(path, config)
    _secure_write_json(path, config, backup=False)
    _scrub_config_backup(path)
    return _announce_config_backup(saved)


def _access_code_file_problem(path):
    """Why the access-code file at ``path`` is not usable, or None."""
    from bambu_cli.config import _access_code_value_problem

    try:
        with open(path, encoding="utf-8-sig") as f:
            value = f.read().strip()
    except OSError as exc:
        return f"access_code_file {_display_path(path)} could not be read ({_exception_for_message(exc)})"
    if _access_code_value_problem(value):
        return f"access_code_file {_display_path(path)} does not hold a real access code"
    return None


def migrate_access_code(config_path=None, access_code_file_path=None, printer_name=None):
    """Move an inline ``access_code`` in config.json into a separate,
    0600-protected ``access_code_file`` and remove the inline value.

    For multi-printer configs, updates only the resolved printer profile
    without altering sibling profiles. Returns a summary dict with a ``status``
    of ``migrated``, ``noop``, or ``error``. Never logs the access code value
    itself.
    """
    from bambu_cli.config import is_multi_printer_config, read_config_json, resolve_printer_config

    path = config_path or _config_path()
    expanded_config = _expand_path(path)
    # utf-8-sig via the canonical reader: a Windows-editor BOM must not make
    # migrate fail (and leave the inline secret in place) on the exact config
    # every other command loads fine.
    config = read_config_json(expanded_config)

    active_printer = None
    if is_multi_printer_config(config):
        _, active_printer = resolve_printer_config(config, printer_name=printer_name)
        target_section = config["printers"][active_printer]
    else:
        if printer_name:
            resolve_printer_config(config, printer_name=printer_name)
        target_section = config

    inline_code = target_section.get("access_code")
    existing_file = target_section.get("access_code_file")

    def _with_printer(payload):
        if active_printer is not None:
            payload["printer"] = active_printer
        return payload

    # Both keys present: the inline code silently wins in load_access_code, so
    # refusing to touch it (the old no-op) left the plaintext secret in config
    # forever and the file rotation ignored. Strip the stale inline key instead
    # of no-op'ing when access_code_file is already configured.
    if existing_file:
        if not inline_code:
            return _with_printer(
                {
                    "status": "noop",
                    "reason": "access_code_file is already configured; nothing to migrate.",
                    "config_path": _display_path(expanded_config),
                    "access_code_file": _display_path(resolve_access_code_path(existing_file, expanded_config)),
                }
            )
        expanded_existing = resolve_access_code_path(existing_file, expanded_config)
        cwd_hint = access_code_cwd_hint(existing_file, expanded_config)
        if cwd_hint:
            return _with_printer({"status": "error", "reason": cwd_hint, "config_path": _display_path(expanded_config)})
        if not os.path.exists(expanded_existing):
            # The configured file was never written: the inline value is the only
            # working copy, so move it there rather than deleting it.
            _secure_write_text(expanded_existing, str(inline_code).rstrip("\r\n") + "\n")
            del target_section["access_code"]
            backup = _secure_write_json_no_secret_backup(path, config)
            return _with_printer(
                {
                    "status": "migrated",
                    "reason": "Wrote the inline access_code to the configured access_code_file, which did not exist.",
                    "config_path": _display_path(expanded_config),
                    "access_code_file": _display_path(expanded_existing),
                    "config_backup": backup,
                }
            )
        problem = _access_code_file_problem(expanded_existing)
        if problem:
            # Deleting the inline key here would leave no usable code at all.
            return _with_printer(
                {
                    "status": "error",
                    "reason": f"{problem}; the inline access_code was kept. Fix the file, then run the migration again.",
                    "config_path": _display_path(expanded_config),
                    "access_code_file": _display_path(expanded_existing),
                }
            )
        del target_section["access_code"]
        backup = _secure_write_json_no_secret_backup(path, config)
        return _with_printer(
            {
                "status": "migrated",
                "reason": "Removed stale inline access_code; access_code_file was already configured.",
                "config_path": _display_path(expanded_config),
                "access_code_file": _display_path(expanded_existing),
                "config_backup": backup,
            }
        )

    if not inline_code:
        return _with_printer(
            {
                "status": "noop",
                "reason": "No inline access_code found in config.",
                "config_path": _display_path(expanded_config),
            }
        )

    if access_code_file_path:
        target = access_code_file_path
    elif config_path:
        from bambu_cli.config import sanitize_profile_filename

        filename = f"access_code_{sanitize_profile_filename(active_printer)}" if active_printer else "access_code"
        config_dir = os.path.dirname(expanded_config)
        target = os.path.join(config_dir, filename) if config_dir else os.path.abspath(f"bambu_{filename}")
    else:
        target = _default_access_code_file_path(printer_name=active_printer)
    expanded_target = resolve_access_code_path(target, expanded_config)
    inline_secret = str(inline_code).rstrip("\r\n") + "\n"
    # Whether the target existed BEFORE this call. Gates the orphan cleanup on a
    # config-write failure: we may only unlink a secret file *we just created*,
    # never a pre-existing identical file we resumed onto (that is a prior run's
    # legitimate output and must survive for the retry).
    target_preexisted = os.path.exists(expanded_target)
    if target_preexisted:
        # A pre-existing target is normally a refusal (don't clobber an unrelated
        # secret). But a prior migration attempt that wrote the secret file and
        # then failed on the config write leaves *our own* identical output here;
        # tolerating that makes the two-write migration idempotent/retryable
        # instead of wedging every retry behind "target already exists".
        try:
            with open(expanded_target, encoding="utf-8-sig") as f:
                existing_secret = f.read().rstrip("\r\n") + "\n"
        except OSError:
            existing_secret = None
        if existing_secret != inline_secret:
            return _with_printer(
                {
                    "status": "error",
                    "reason": f"Target access-code file already exists: {_display_path(expanded_target)}",
                    "config_path": _display_path(expanded_config),
                    "access_code_file": _display_path(expanded_target),
                }
            )
        # else: fall through — the file already holds exactly the code we would
        # write, so this is a resumed migration; finish the config write.
    else:
        # If this raises, nothing was written on the config side yet — no orphan.
        _secure_write_text(expanded_target, inline_secret)

    target_section["access_code_file"] = target
    del target_section["access_code"]
    try:
        backup = _secure_write_json_no_secret_backup(path, config)
    except OSError:
        # The config write failed but the secret file now exists. Best-effort
        # remove our own orphan so a retry is not blocked by "target already
        # exists" — but only if we CREATED it this call. A pre-existing identical
        # file we resumed onto is a prior run's output; leave it for the retry.
        if not target_preexisted:
            try:
                os.unlink(expanded_target)
            except OSError:
                pass
        raise

    return _with_printer(
        {
            "status": "migrated",
            "config_path": _display_path(expanded_config),
            "access_code_file": _display_path(expanded_target),
            "config_backup": backup,
        }
    )


def _cmd_migrate_access_code(args):
    """Non-interactive: move inline access_code into access_code_file.

    Wired up via the ``plate setup --migrate-access-code`` flag.
    """
    from bambu_cli.config import resolve_requested_printer

    try:
        result = migrate_access_code(
            config_path=_config_path(),
            access_code_file_path=_namespace_get(args, "access_code_file"),
            printer_name=resolve_requested_printer(args),
        )
    except FileNotFoundError:
        message = f"Config not found: {_display_path(_config_path())}"
        _setup_json_error(args, message)
    except (OSError, ValueError) as exc:
        message = f"Could not migrate access code: {_exception_for_message(exc)}"
        _setup_json_error(args, message)

    status = result["status"]
    if status == "migrated":
        logger.info(f"✅ Moved access_code to {result['access_code_file']}; config.json updated.")
    elif status == "noop":
        logger.info(result["reason"])
    else:
        logger.error(result["reason"])

    if _namespace_get(args, "json", False):
        from bambu_cli.contracts import MigrateAccessCode

        emit_json(
            MigrateAccessCode(
                status=status,
                command="migrate-access-code",
                config_path=result.get("config_path"),
                access_code_file=result.get("access_code_file"),
                reason=result.get("reason"),
                printer=result.get("printer"),
                config_backup=result.get("config_backup"),
            )
        )
    if status == "error":
        abort("", exit_code=EXIT_CONFIG_ERROR)
