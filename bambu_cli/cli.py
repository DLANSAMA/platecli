import ipaddress
import logging
import sys
from types import TracebackType

import bambu_cli.utils as utils
from bambu_cli.errors import BambuError

# Logging
from bambu_cli.logging_utils import TerminalSafeLogFilter, logger, safe_log_error

# Path / JSON / argparse helpers extracted from this module (roadmap B.4).
# Aliased to their historical underscore names for internal use here.
from .argutils import exit_code_from_system_exit as _exit_code_from_system_exit
from .argutils import explicit_printer_from_args as _explicit_printer_from_args
from .argutils import namespace_get as _namespace_get
from .argutils import setup_args_provided as _setup_args_provided
from .cliparse import (  # noqa: F401
    JsonArgumentParser,
    _add_job_arguments,
    _add_slice_override_args,
    _argv_json_requested,
    _guess_command_from_argv,
    _SilentArgumentParser,
    _SilentParseError,
    build_parser,
    first_run_text,
    get_global_parser,
    parse_cli_args,
)
from .constants import (
    EXIT_COMMAND_ERROR,
    EXIT_CONFIG_ERROR,
    EXIT_SUCCESS,
    PRINTER_NETWORK_COMMANDS,
)

# The argparse tree lives in bambu_cli.cliparse so domain code can build a
# namespace without importing this entrypoint (audit item A1). Re-exported here
# because build_parser() is the documented source of truth for the command set,
# and the help/workflow smokes plus several tests import it from this module.
from .jsonio import json_mode_requested as _json_mode_requested
from .utils import emit_json, write_error_envelope


def _lazy_printer_factory(ctx):
    from bambu_cli.printer import _default_printer_factory

    return _default_printer_factory(ctx)


def _ensure_printer_factory():
    from bambu_cli.context import get_printer_factory, set_printer_factory

    if get_printer_factory() is None:
        set_printer_factory(_lazy_printer_factory)


_ensure_printer_factory()


class _CurrentStderrFilter(logging.Filter):
    """Keep a stderr StreamHandler bound to the active ``sys.stderr``."""

    def __init__(self, handler: logging.Handler) -> None:
        super().__init__()
        self._handler = handler

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(self._handler, logging.StreamHandler) and self._handler.stream is not sys.stderr:
            self._handler.stream = sys.stderr
        return True


def _lazy_rich_excepthook(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_traceback: TracebackType | None,
) -> None:
    """Install Rich's traceback hook on demand when an uncaught exception escapes."""
    try:
        from rich.traceback import install

        install(show_locals=False)
    except Exception:
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    if sys.excepthook is _lazy_rich_excepthook:
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    sys.excepthook(exc_type, exc_value, exc_traceback)


def setup_logging(verbose=False, json_mode=False):
    logging_module = logging
    sys_module = sys

    handler: logging.Handler
    if json_mode:
        stream = sys_module.stderr
        handler = logging_module.StreamHandler(stream)
        formatter = logging_module.Formatter("%(levelname)s: %(message)s")
        handler.setFormatter(formatter)
        handler.addFilter(_CurrentStderrFilter(handler))
    else:
        try:
            from rich.console import Console
            from rich.logging import RichHandler

            sys_module.excepthook = _lazy_rich_excepthook
            console = Console(stderr=True)
            # file.py:line origin column is developer detail — only show it with --verbose.
            # markup=False is mandatory: log lines interpolate user-controlled filenames, and rich
            # would parse 'part[v2].stl' as a style tag (silently dropping it) or raise MarkupError
            # on 'a[/b]c.stl'. No logger call in bambu_cli/ uses markup tags (verified by grep); the
            # only '[bold blue]' strings are rich Progress TextColumn templates, which are unaffected.
            handler = RichHandler(console=console, rich_tracebacks=True, markup=False, show_path=verbose)
        except ImportError:
            stream = sys_module.stderr
            handler = logging_module.StreamHandler(stream)
            formatter = logging_module.Formatter("%(levelname)s: %(message)s")
            handler.setFormatter(formatter)
            handler.addFilter(_CurrentStderrFilter(handler))

    handler.addFilter(TerminalSafeLogFilter())

    level = logging_module.DEBUG if verbose else logging_module.INFO
    root = logging_module.getLogger()
    for h in root.handlers[:]:
        root.removeHandler(h)
    for h in logger.handlers[:]:
        logger.removeHandler(h)

    logger.propagate = False  # type: ignore[attr-defined]  # LoggerProxy accepts instance attrs
    logger.setLevel(level)
    logger.addHandler(handler)
    logging_module.getLogger("paho").setLevel(logging_module.WARNING)


def _bare_plate_should_launch_wizard(args):
    """Decide whether bare `plate` (no subcommand) launches the guided wizard.

    Plan §11 Q1 (binding): launch only when stdin AND stdout are both TTYs and
    --json was not passed. Requiring both streams keeps the script pattern
    "TTY stdin, redirected stdout" on today's help path. --json forces help too,
    since interactive mode has no machine contract. Any machine-use context
    (CI, pipes, subprocess) is therefore unaffected — a zero-breakage default flip.
    """
    if getattr(args, "cmd", None):
        return False
    if getattr(args, "version", False):
        return False
    if _json_mode_requested(args):
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


def _requires_printer_dns_check(args):
    if bool(getattr(args, "sim", False)):
        return False
    if args.cmd not in PRINTER_NETWORK_COMMANDS:
        return False
    return not (
        args.cmd in ("job", "send")
        and (bool(_namespace_get(args, "dry_run", False)) or bool(_namespace_get(args, "list_files", False)))
    )


def _json_setup_should_be_noninteractive(args):
    return (
        args.cmd == "setup"
        and bool(getattr(args, "json", False))
        and not _namespace_get(args, "migrate_access_code", False)
        and not _setup_args_provided(args)
        and not sys.stdin.isatty()
    )


def _resolve_command(name):
    """Look up the cmd_* handler for a command on bambu_cli.commands.

    Tests inject or patch ``bambu_cli.commands.cmd_*`` rather than the
    former ``bambu_cli.bambu`` facade.
    """
    func_name = "cmd_job" if name in ("job", "send") else f"cmd_{name}"
    from bambu_cli import commands as commands_mod

    return getattr(commands_mod, func_name, None)


def _safe_log_error(message, **kwargs):
    """Backwards-compatible alias for the shared helper in ``logging_utils``.

    The implementation lives in ``bambu_cli.logging_utils.safe_log_error`` so the whole
    package shares one copy; this name is kept because existing tests patch/call it here.
    """
    safe_log_error(message, **kwargs)


def main():
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    args = parse_cli_args()
    if getattr(args, "version", False):
        from bambu_cli.constants import VERSION

        if bool(getattr(args, "json", False)):
            from .contracts import Version

            emit_json(Version(status="ok", command="version", version=VERSION))
        else:
            print(f"plate {VERSION}")
        return
    if not args.cmd and bool(getattr(args, "json", False)):
        from .contracts import ErrorEnvelope

        emit_json(
            ErrorEnvelope(
                status="error",
                command="main",
                failed_step="parse",
                exit_code=EXIT_COMMAND_ERROR,
                error="Missing subcommand. Put --json with a command that supports it.",
            )
        )
        sys.exit(EXIT_COMMAND_ERROR)

    verbose_val = getattr(args, "verbose", False)
    json_mode_val = _json_mode_requested(args)
    if json_mode_val:
        setup_logging(verbose_val, json_mode=json_mode_val)
    else:
        setup_logging(verbose_val)
    simulation = bool(getattr(args, "sim", False))
    if simulation:
        logger.info("🤖 Simulation mode enabled.")

    def _handle_bambu_error(exc, command_name):
        # Expected domain failures: log the message only (no traceback noise for agents).
        msg = str(exc)
        # Emit the machine-readable envelope FIRST: stdout must stay parseable even if the
        # human-readable log line below fails to render.
        if _json_mode_requested(args) and not utils._JSON_EMITTED:
            extra = dict(getattr(exc, "extra", None) or {})
            if exc.detail:
                extra["detail"] = exc.detail
            if exc.next_command:
                extra["next_command"] = exc.next_command
            write_error_envelope(
                args,
                command_name,
                exc.exit_code,
                msg,
                failed_step=exc.failed_step,
                **extra,
            )
        # Sites that raise through emit_json_error have already logged the line
        # (exc.logged); printing it here again was the "every error twice" bug.
        if msg and not msg.startswith("Command failed (exit ") and not getattr(exc, "logged", False):
            _safe_log_error(msg)
        sys.exit(exc.exit_code)

    from bambu_cli.config import load_config, resolve_requested_printer

    requested_printer = resolve_requested_printer(args)
    # Commands that manage config.json directly (setup creating a new profile,
    # config show/list/use/remove) or run in simulation mode must not fail here
    # because --printer names a not-yet-created or being-managed profile.
    skip_profile_load = simulation or args.cmd in ("setup", "config", "preflight")
    defer_multi_profile = (
        not simulation
        and requested_printer is None
        and (args.cmd in ("go", "tui") or _bare_plate_should_launch_wizard(args))
    )
    if not skip_profile_load:
        try:
            load_config(
                exit_on_fail=False,
                printer_name=requested_printer,
                allow_unresolved_multi=defer_multi_profile,
            )
        except BambuError as exc:
            _handle_bambu_error(exc, args.cmd or "main")

    # load_config installs a RuntimeContext from the parsed config; layer the
    # request-scoped flags (simulation / json / SSRF override) onto it.
    from dataclasses import replace

    from bambu_cli import context as _context

    _ctx = _context.get_current()
    _ctx.simulation = simulation
    _ctx.json_mode = _json_mode_requested(args)
    cli_printer = _explicit_printer_from_args(args)
    _ctx.printer_explicit = cli_printer is not None
    if cli_printer is not None:
        _ctx.printer_name = cli_printer
    elif simulation:
        _ctx.printer_name = None
    if simulation:
        # load_config was skipped above, which also skipped the slicer paths.
        from bambu_cli.config import simulation_slicer_paths

        # The simulator is a P1P; it is the one place a model is assumed.
        sim_model = _ctx.settings.printer_model or "P1P"
        _ctx.settings = replace(_ctx.settings, printer_model=sim_model, **simulation_slicer_paths())
    # CLI-only safety override: never read from config.json (avoid a sticky SSRF hole).
    if _namespace_get(args, "allow_private_ips", False):
        _ctx.settings = replace(_ctx.settings, allow_private_ips=True)

    def _handle_interrupt(interrupt_args, command_name):
        # An agent may SIGINT a long `plate … --json` run on timeout. Keep stdout
        # machine-parseable: emit the standard error envelope (like every other
        # failure branch) and send the human line to stderr, not stdout.
        message = "Operation cancelled by user."
        if _json_mode_requested(interrupt_args) and not utils._JSON_EMITTED:
            write_error_envelope(
                interrupt_args,
                command_name,
                EXIT_COMMAND_ERROR,
                message,
                failed_step="interrupted",
            )
        print(f"\n{message}", file=sys.stderr)
        sys.exit(EXIT_COMMAND_ERROR)

    if _json_setup_should_be_noninteractive(args):
        from bambu_cli.setup_cmd import _cmd_setup_noninteractive

        try:
            _cmd_setup_noninteractive(args)
        except (KeyboardInterrupt, EOFError):
            _handle_interrupt(args, "setup")
        except BambuError as exc:
            _handle_bambu_error(exc, "setup")
        except Exception as exc:
            if _json_mode_requested(args) and not utils._JSON_EMITTED:
                write_error_envelope(
                    args,
                    "setup",
                    EXIT_COMMAND_ERROR,
                    f"Unexpected error: {str(exc)}",
                )
            _safe_log_error(f"Uncaught exception: {exc}", exc_info=True)
            sys.exit(EXIT_COMMAND_ERROR)
        return

    # Global settings validation
    if _requires_printer_dns_check(args):
        printer_ip = _context.current_settings().printer_ip
        if printer_ip == "0.0.0.0":
            message = "Printer IP is not configured. Please run `plate setup` first."
            if args.cmd == "doctor":
                # doctor is the "is my setup OK?" command; without a printer the
                # useful checks are the local ones, so name them.
                message += (
                    " No printer yet? `plate preflight` checks the local setup (Python, OrcaSlicer, profiles)"
                    " without one, and `plate --sim status` fakes a printer."
                )
            write_error_envelope(args, args.cmd or "main", EXIT_CONFIG_ERROR, message, failed_step="config")
            logger.error(message)
            sys.exit(EXIT_CONFIG_ERROR)
        try:
            ipaddress.ip_address(printer_ip)
        except ValueError:
            # Not an IP literal, so it has to resolve. _try_resolve_ip is the
            # only bounded lookup available: it returns None on failure *or*
            # timeout. Do not "confirm" its answer with a second
            # socket.getaddrinfo — that call takes no timeout, so on a
            # blackholed DNS server it blocks for the OS resolver's full retry
            # budget, after the configured timeout has already elapsed.
            from bambu_cli.config import get_network_timeout

            timeout = get_network_timeout(args)
            if utils._try_resolve_ip(printer_ip, timeout=timeout) is None:
                message = f"Invalid printer_ip or hostname in config: {printer_ip}"
                write_error_envelope(args, args.cmd or "main", EXIT_CONFIG_ERROR, message, failed_step="config")
                logger.error(message)
                sys.exit(EXIT_CONFIG_ERROR)

    _handler = _resolve_command(args.cmd)
    if _handler is not None:
        try:
            _handler(args)
        except SystemExit as exc:
            exit_code = _exit_code_from_system_exit(exc)
            if exit_code != EXIT_SUCCESS and _json_mode_requested(args) and not utils._JSON_EMITTED:
                write_error_envelope(
                    args,
                    args.cmd,
                    exit_code,
                    f"{args.cmd} failed; see stderr for details",
                )
            raise
        except (KeyboardInterrupt, EOFError):
            _handle_interrupt(args, args.cmd)
        except BambuError as exc:
            _handle_bambu_error(exc, args.cmd)
        except Exception as exc:
            # Envelope first — see _safe_log_error: a logging failure must not eat stdout.
            if _json_mode_requested(args) and not utils._JSON_EMITTED:
                write_error_envelope(
                    args,
                    args.cmd,
                    EXIT_COMMAND_ERROR,
                    f"Unexpected error: {str(exc)}",
                )
            _safe_log_error(f"Uncaught exception: {exc}", exc_info=True)
            sys.exit(EXIT_COMMAND_ERROR)
    elif _bare_plate_should_launch_wizard(args):
        # Bare `plate` on an interactive terminal (both stdin and stdout are TTYs)
        # and without --json launches the guided wizard — the highest-leverage
        # ease-of-use win for someone who just installed `plate` and typed it to
        # see what happens (plan §11 Q1). Any machine-use flag (--json) or a
        # non-TTY stream (CI, pipes, subprocess, `plate | less`) gets the short
        # first-run text below on stderr and EXIT_COMMAND_ERROR — never the
        # wizard or the TUI.
        _go = _resolve_command("go")
        if _go is None:  # pragma: no cover -- go is always registered
            print(first_run_text(), file=sys.stderr)
            sys.exit(EXIT_COMMAND_ERROR)
        args.cmd = "go"
        try:
            _go(args)
        except (KeyboardInterrupt, EOFError):
            _handle_interrupt(args, "go")
        except BambuError as exc:
            _handle_bambu_error(exc, "go")
    else:
        # Bare `plate` without a terminal: a person reading this has probably
        # just installed it, so say what to do next instead of dumping every
        # subcommand. Still a usage error for scripts (exit 5, stdout untouched).
        print(first_run_text(), file=sys.stderr)
        sys.exit(EXIT_COMMAND_ERROR)


if __name__ == "__main__":
    main()
