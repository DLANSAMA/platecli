"""argparse / argument-coercion helpers shared by the CLI and domain modules.

Extracted from ``bambu_cli.cli`` (roadmap B.4). These read values off an
``argparse.Namespace`` (or a stand-in) and normalize exit codes for
machine-readable summaries. They never terminate the process; domain callers
raise ``BambuError`` / ``abort`` instead.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from typing import Any

from .constants import EXIT_COMMAND_ERROR, EXIT_SUCCESS

__all__ = [
    "build_next_command",
    "exit_code_from_system_exit",
    "explicit_printer_from_args",
    "format_plate_command",
    "namespace_get",
    "setup_args_provided",
]


def namespace_get(args, name, default=None):
    """Read a value from an argparse.Namespace; ``default`` for anything without a ``__dict__``."""
    try:
        return vars(args).get(name, default)
    except TypeError:
        return default


def explicit_printer_from_args(args: Any) -> str | None:
    """Return the explicit ``--printer`` value from ``args``, or None."""
    if args is None:
        return None
    raw = namespace_get(args, "printer")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _explicit_printer_from_context(ctx: Any) -> str | None:
    """Return ``ctx.printer_name`` only when ``--printer`` was explicitly supplied."""
    if ctx is None or getattr(ctx, "printer_explicit", False) is not True:
        return None
    raw = getattr(ctx, "printer_name", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def build_next_command(
    tokens: Sequence[str],
    *,
    args: Any = None,
    ctx: Any = None,
    printer: str | None = None,
) -> list[str]:
    """Build a ``next_command`` token list, prepending ``--printer <name>`` when active.

    Precedence:
    1. Explicit ``printer`` argument (if non-empty string).
    2. ``args.printer`` from the parsed CLI namespace.
    3. ``ctx.printer_name`` only when ``ctx.printer_explicit is True`` (i.e.
       ``--printer`` was passed on the invocation, not resolved from
       ``default_printer`` in config.json).

    ``["--printer", name]`` is prepended before the subcommand token so it
    parses cleanly for both top-level and nested subcommands (including
    ``ams change`` and ``ams retry-load``).
    """
    token_list = [str(token) for token in tokens]
    target = printer.strip() if isinstance(printer, str) and printer.strip() else None
    if target is None:
        target = explicit_printer_from_args(args)
    if target is None:
        target = _explicit_printer_from_context(ctx)
    if target and not (len(token_list) >= 2 and token_list[0] == "--printer"):
        return ["--printer", target, *token_list]
    return token_list


def format_plate_command(tokens: Sequence[str], *, include_json: bool = True) -> str:
    """Format subcommand tokens as a shell-quoted ``plate`` command string."""
    filtered = [str(token) for token in tokens if include_json or token != "--json"]
    return shlex.join(["plate", *filtered])


def exit_code_from_system_exit(exc, default=EXIT_COMMAND_ERROR):
    """Normalize SystemExit / BambuError codes for machine-readable summaries."""
    code = getattr(exc, "exit_code", None)
    if code is None:
        code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    if code is None:
        return EXIT_SUCCESS
    return default


def setup_args_provided(args):
    return (
        any(
            namespace_get(args, attr) is not None
            for attr in (
                "printer_ip",
                "serial",
                "access_code",
                "access_code_env",
                "access_code_file",
                "model",
                "nozzle",
                # These alone used to start the interactive wizard, which ignored them.
                "orca_slicer",
                "profiles_dir",
                "cert_fingerprint",
            )
        )
        or bool(namespace_get(args, "insecure_tls", False))
        or bool(namespace_get(args, "force", False))
    )
