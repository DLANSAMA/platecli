"""Process-wide logger used by production modules.

``LoggerProxy`` always delegates to a replaceable backend. A caller (a test, an
embedding application) installs its own logger with ``set_logger`` without
patching ``bambu_cli.bambu.logger`` or each consumer module's import binding.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from bambu_cli.textsafe import display_safe

_BACKEND: Any = logging.getLogger("bambu")


def sanitize_log_text(value: Any, replacement: str = "?") -> str:
    """Sanitize control and bidi characters for log output while preserving ``\\n``.

    Delegates per-line sanitization to :func:`bambu_cli.textsafe.display_safe` so
    C0 controls (except intentional newlines), DEL, C1 controls (``0x80-0x9F``),
    and Unicode bidi/line-separator format characters are replaced consistently.
    """
    text = str(value if value is not None else "")
    if "\n" not in text:
        return display_safe(text, replacement=replacement)
    return "\n".join(display_safe(line, replacement=replacement) for line in text.split("\n"))


class TerminalSafeLogFilter(logging.Filter):
    """Sanitize terminal control and bidi sequences on formatted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
        except Exception:
            formatted = str(record.msg)
        sanitized = sanitize_log_text(formatted)
        if sanitized != formatted:
            record.msg = sanitized
            record.args = None
        return True


class LoggerProxy:
    """Attribute-forwarding proxy to the current process logger backend.

    Only ``__getattr__`` is forwarded so ``patch.object(logger, "warning")`` and
    attribute assignment (e.g. ``logger.propagate = False`` in setup_logging)
    stay on the proxy instance and do not rebind the real logging.Logger.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(_BACKEND, name)


logger = LoggerProxy()


def set_logger(backend: Any) -> None:
    """Replace the process logger backend with any object that has the logging methods."""
    global _BACKEND
    _BACKEND = backend


def reset_logger() -> None:
    """Restore the default ``logging.getLogger("bambu")`` backend."""
    global _BACKEND
    _BACKEND = logging.getLogger("bambu")


def safe_log_error(message: Any, **kwargs: Any) -> None:
    """Log an error without ever letting the logging layer abort the process.

    The --json contract (README "Built for AI agents") promises a parseable envelope on
    every run. A handler that raises while formatting a user-controlled string (rich
    markup, encoding, a broken stream) must not be able to swallow that envelope, so
    failures here degrade to a bare stderr write.

    Only ``Exception`` is caught, so ``KeyboardInterrupt``/``SystemExit`` still propagate.
    """
    try:
        logger.error(message, **kwargs)
    except Exception:
        # Logging must never be fatal; fall back to the rawest possible write.
        try:
            print(f"ERROR: {sanitize_log_text(message)}", file=sys.stderr)
        except Exception:
            pass
