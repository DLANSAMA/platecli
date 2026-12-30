"""Structured exception hierarchy for the CLI's JSON error contract.

Command implementations raise these instead of calling ``sys.exit``. ``cli.main()``
translates them into process exit codes and the standard ``--json`` error payload.
"""

from __future__ import annotations

from typing import NoReturn

from bambu_cli.constants import (
    EXIT_COMMAND_ERROR,
    EXIT_CONFIG_ERROR,
    EXIT_FILE_ERROR,
    EXIT_NETWORK_ERROR,
    EXIT_PRINTER_ERROR,
    EXIT_TIMEOUT,
)

__all__ = [
    "BambuError",
    "ConfigError",
    "PrinterConnectionError",
    "AuthError",
    "TLSError",
    "UploadError",
    "DownloadRejected",
    "SliceError",
    "NetworkError",
    "FileError",
    "TimeoutError",
    "PrinterStatusIncomplete",
    "CommandUnconfirmed",
    "PrinterError",
    "abort",
]


class BambuError(Exception):
    """Base class for structured CLI failures; carries JSON-contract fields.

    Attributes:
        detail: Extra machine-readable context to include in the JSON payload.
        next_command: An optional suggested follow-up command for the user.
        exit_code: Process exit code to use when this error escapes ``main()``.
        failed_step: Which pipeline stage failed (e.g. "config", "connect").
        logged: True when the raising site already wrote the human-readable
            ERROR line, so ``cli.main`` must not print the same message again.
    """

    exit_code: int = EXIT_COMMAND_ERROR
    failed_step: str | None = None

    def __init__(
        self,
        message,
        *,
        detail=None,
        next_command=None,
        exit_code=None,
        failed_step=None,
        extra=None,
        logged=False,
    ):
        super().__init__(message)
        self.detail = detail or {}
        self.next_command = next_command
        self.extra = extra or {}
        self.logged = bool(logged)
        if exit_code is not None:
            self.exit_code = exit_code
        if failed_step is not None:
            self.failed_step = failed_step

    def to_error_payload(self, command: str) -> dict:
        """Shape job/support reads when a step raises instead of emitting JSON."""
        payload = {
            "status": "error",
            "command": command,
            "exit_code": self.exit_code,
            "error": str(self),
        }
        if self.failed_step:
            payload["failed_step"] = self.failed_step
        payload.update(self.extra or {})
        if self.detail:
            payload["detail"] = self.detail
        if self.next_command:
            payload["next_command"] = self.next_command
        return payload


class ConfigError(BambuError):
    """Raised when the CLI configuration is missing or invalid."""

    exit_code = EXIT_CONFIG_ERROR
    failed_step = "config"


class PrinterConnectionError(BambuError):
    """Raised when the CLI fails to connect to the printer."""

    failed_step = "connect"


class AuthError(PrinterConnectionError):
    """Raised when the printer rejects credentials; not retryable."""

    exit_code = EXIT_NETWORK_ERROR
    failed_step = "connect"


class TLSError(PrinterConnectionError):
    """Raised on deterministic TLS failures (pin mismatch, cert verify, handshake); not retryable."""

    exit_code = EXIT_NETWORK_ERROR
    failed_step = "tls"

    def __init__(
        self,
        message: str,
        *,
        transport: str | None = None,
        reason: str | None = None,
        detail: dict | None = None,
        next_command=None,
        exit_code: int | None = None,
        failed_step: str | None = None,
        extra: dict | None = None,
        logged: bool = False,
    ):
        merged_detail = dict(detail or {})
        if transport is not None:
            merged_detail.setdefault("transport", transport)
        if reason is not None:
            merged_detail.setdefault("reason", reason)
        super().__init__(
            message,
            detail=merged_detail,
            next_command=["doctor"] if next_command is None else next_command,
            exit_code=exit_code,
            failed_step=failed_step,
            extra=extra,
            logged=logged,
        )


class UploadError(BambuError):
    """Raised when uploading a file to the printer fails."""

    failed_step = "upload"


class DownloadRejected(BambuError):
    """Raised when a download is rejected (SSRF, size, type, archive)."""

    failed_step = "download"


class SliceError(BambuError):
    """Raised when slicing a model with OrcaSlicer fails."""

    failed_step = "slice"


class NetworkError(BambuError):
    """Raised on MQTT/FTPS/network failures."""

    exit_code = EXIT_NETWORK_ERROR
    failed_step = "network"


class FileError(BambuError):
    """Raised on local or remote file validation failures."""

    exit_code = EXIT_FILE_ERROR
    failed_step = "file"


class TimeoutError(BambuError):  # noqa: A001 — deliberate domain name, not builtin shadow for callers
    """Raised when a printer or slicer operation times out."""

    exit_code = EXIT_TIMEOUT
    failed_step = "timeout"


class PrinterStatusIncomplete(TimeoutError):
    """Raised when the printer sent only incremental deltas, never a full snapshot.

    The printer publishes partial updates on the MQTT report topic and answers
    ``pushall`` with the complete state. Returning a delta as if it were a
    snapshot hands agents a `printer` object missing `gcode_state`, so this is
    raised instead of emitting one.
    """

    failed_step = "status"


class CommandUnconfirmed(TimeoutError):
    """A printer command was published but its MQTT acknowledgement never came.

    The printer may already have run it, so it is never re-sent automatically
    and must not be reported as "not sent": a caller that retries could run a
    move or an extrusion twice. ``extra`` carries ``sent=True`` and
    ``acknowledged=False``. ``interrupted`` is true when Ctrl-C ended the wait.
    """

    failed_step = "mqtt"
    interrupted = False


class PrinterError(BambuError):
    """Raised when the printer reports a job/device error."""

    exit_code = EXIT_PRINTER_ERROR
    failed_step = "printer"


_EXIT_TO_EXC = {
    EXIT_CONFIG_ERROR: ConfigError,
    EXIT_NETWORK_ERROR: NetworkError,
    EXIT_FILE_ERROR: FileError,
    EXIT_PRINTER_ERROR: PrinterError,
    EXIT_COMMAND_ERROR: BambuError,
    EXIT_TIMEOUT: TimeoutError,
}


def abort(
    message: str = "",
    *,
    exit_code: int = EXIT_COMMAND_ERROR,
    failed_step=None,
    detail=None,
    next_command=None,
    extra=None,
    command: str | None = None,
    logged: bool = False,
) -> NoReturn:
    """Raise the appropriate structured error for ``exit_code`` (domain code never calls ``sys.exit``).

    ``command`` is accepted so leftover ``emit_json_error`` call sites can pass
    it through; the exception does not store it — callers that need a payload
    use ``BambuError.to_error_payload(command)``. Pass ``logged=True`` when the
    caller has already written the ERROR line so it is not printed twice.
    """
    extra = dict(extra or {})
    resolved = message or f"Command failed (exit {exit_code})"
    cls = _EXIT_TO_EXC.get(exit_code, BambuError)
    raise cls(
        resolved,
        exit_code=exit_code,
        failed_step=failed_step,
        detail=detail,
        next_command=next_command,
        extra=extra,
        logged=logged,
    )
