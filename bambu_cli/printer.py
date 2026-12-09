import contextlib
import logging
import os
import secrets
import ssl
import threading
import time
from typing import Any

from bambu_cli.constants import PRINTER_MODEL_DIR
from bambu_cli.context import set_printer_factory
from bambu_cli.fsutil import _has_command_injection_chars
from bambu_cli.protocols import mqtt as mqtt_protocol

logger = logging.getLogger("bambu.printer")


# mypy-friendly exception tuples (star-unpack of ftplib.all_errors is rejected).
def _ftp_ssl_errors() -> tuple[type[BaseException], ...]:
    import ftplib

    return ftplib.all_errors + (ssl.SSLError,)


def _ftp_ssl_os_errors() -> tuple[type[BaseException], ...]:
    import ftplib

    return ftplib.all_errors + (ssl.SSLError, OSError)


def _ftp_size_errors() -> tuple[type[BaseException], ...]:
    import ftplib

    return ftplib.all_errors + (ssl.SSLError, TypeError, ValueError)


class BambuPrinter:
    """
    A unified client for communicating with a Bambu Lab 3D printer over local network (MQTT & FTPS).
    """

    def __init__(
        self,
        ip: str,
        serial: str,
        access_code: str,
        insecure_tls: bool = False,
        cert_fingerprint: str | None = None,
        simulation_mode: bool = False,
        mqtt_port: int = 8883,
    ):
        self.ip = ip
        self.serial = serial
        self.access_code = access_code
        self.insecure_tls = insecure_tls
        self.cert_fingerprint = cert_fingerprint
        self.simulation_mode = simulation_mode
        self.mqtt_port = mqtt_port

        # Network timeouts
        self.mqtt_timeout = 5.0
        self.ftps_timeout = 15.0

        # Long-lived MQTT session. None for one-shot CLI (connect + teardown).
        # The TUI calls hold_mqtt() so dashboard/monitor refreshes reuse one
        # TLS connection instead of opening a new one every 10s.
        self._mqtt_session: Any = None
        self._mqtt_hold_lock = threading.Lock()
        # Last FTPS transfer: True if SIZE matched, False if SIZE was missing.
        self.last_size_verified: bool | None = None

    def hold_mqtt(self, *, client_factory=None) -> None:
        """Keep one MQTT client for subsequent status/send_command/get_version.

        No-op in simulation mode (nothing opens a socket). Safe to call twice.
        Pair with ``release_mqtt()`` so the loop thread and socket do not leak.
        """
        if self.simulation_mode:
            return
        with self._mqtt_hold_lock:
            if self._mqtt_session is None:
                from bambu_cli.protocols.mqtt_session import MqttSession

                self._mqtt_session = MqttSession(self, client_factory=client_factory)

    def release_mqtt(self) -> None:
        """Disconnect a held MQTT session. Safe to call twice."""
        with self._mqtt_hold_lock:
            session = self._mqtt_session
            self._mqtt_session = None
        if session is not None:
            session.close()

    @property
    def mqtt_held(self) -> bool:
        return self._mqtt_session is not None

    def send_command(self, payload: str, timeout: float | None = None, retries: int = 2) -> bool:
        """Send a JSON command payload via MQTT."""
        return mqtt_protocol.send_command(self, payload, timeout=timeout, retries=retries)

    def status(
        self, timeout: float | None = None, retries: int = 2, *, require_complete: bool = True
    ) -> dict[str, Any] | None:
        """Get the printer status via MQTT.

        Returns a merged, complete state snapshot. Pass ``require_complete=False``
        to accept the first report-topic message instead, for liveness probes
        that do not read individual fields.
        """
        return mqtt_protocol.get_status(self, timeout=timeout, retries=retries, require_complete=require_complete)

    @contextlib.contextmanager
    def get_ftp_client(self, timeout: float | None = None):
        """Context manager to get a connected FTP client."""
        from bambu_cli.protocols import ftps as ftps_protocol

        if timeout is None:
            timeout = self.ftps_timeout
        client = ftps_protocol._create_raw_ftp(self, timeout=timeout)
        try:
            yield client
        finally:
            # Bambu's FTPS control channel can hang in quit(); close() tears
            # the socket down without waiting for the 221 reply.
            try:
                client.close()
            except _ftp_ssl_errors():
                pass

    def _probe_remote_size(self, ftp, remote_path: str) -> int | None:
        """Best-effort remote file size lookup. Returns None if unavailable."""
        try:
            size = ftp.size(remote_path)
            return int(size) if size is not None else None
        except _ftp_size_errors():
            return None

    def _backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with jitter, in seconds."""
        base = min(5 * (2**attempt), 30)
        return base + secrets.SystemRandom().uniform(0, base * 0.25)

    def _delete_remote_quiet(self, ftp, remote_path: str) -> None:
        import ftplib

        try:
            ftp.delete(remote_path)
        except ftplib.all_errors:
            pass

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        timeout: float | None = None,
        progress_callback=None,
        on_resume=None,
        sleep=None,
    ) -> bool:
        """Upload a file via FTPS as a verified state machine: (fresh|probe) -> (resume|restart) -> transfer -> verify."""
        # Resolve the default at call time, not definition time, so a patched
        # time.sleep takes effect (a default bound at import costs real seconds).
        import ftplib

        sleep = sleep or time.sleep
        if _has_command_injection_chars(remote_path):
            logger.error(f"Upload failed: unsafe remote path {remote_path!r}")
            return False
        filesize = os.path.getsize(local_path)
        max_retries = 3
        uploaded_bytes = 0
        attempted_transfer = False

        for attempt in range(max_retries + 1):
            try:
                with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
                    if attempt == 0:
                        self._delete_remote_quiet(ftp, remote_path)
                    with open(local_path, "rb") as f:
                        if uploaded_bytes > 0:
                            logger.info(f"🔄 Resuming from {uploaded_bytes // 1024}KB...")
                            if on_resume:
                                on_resume(uploaded_bytes)
                            f.seek(uploaded_bytes)
                        attempted_transfer = True
                        ftp.storbinary(
                            f"STOR {remote_path}",
                            f,
                            blocksize=1048576,
                            rest=uploaded_bytes if uploaded_bytes > 0 else None,
                            callback=progress_callback,
                        )

                    # Transfer completed without raising; verify before trusting it.
                    remote_size = self._probe_remote_size(ftp, remote_path)
                    if remote_size is None:
                        # Server doesn't support SIZE (or it failed) after a successful STOR.
                        # Don't turn flaky SIZE support into a new failure mode.
                        logger.warning(f"⚠️ Could not verify remote size for {remote_path}; assuming upload succeeded.")
                        self.last_size_verified = False
                        return True
                    if remote_size == filesize:
                        self.last_size_verified = True
                        return True

                    # Sizes disagree even though STOR didn't raise; treat as a failed
                    # attempt and retry rather than declaring success on garbage data.
                    logger.warning(
                        f"⚠️ Upload attempt {attempt + 1} failed: size mismatch (remote {remote_size}, expected {filesize})"
                    )
                    if remote_size < filesize:
                        uploaded_bytes = remote_size
                    else:
                        # Impossible state (remote larger than local); restart from zero.
                        self._delete_remote_quiet(ftp, remote_path)
                        uploaded_bytes = 0
                    if attempt < max_retries:
                        delay = self._backoff_delay(attempt)
                        logger.info(f"   Retrying in {delay:.1f}s...")
                        sleep(delay)
                        continue
                    else:
                        logger.error(f"Upload failed: size mismatch after {max_retries + 1} attempts")
                        return False
            except ftplib.error_perm as e:
                # Permanent errors (530 bad access code, 550 permission denied)
                # will not succeed on retry; fail fast with a clear message.
                code = str(e)[:3]
                if code == "530":
                    logger.error(f"Upload failed: printer rejected login ({e}). Check your access code.")
                else:
                    logger.error(f"Upload failed: {e}")
                return False
            except _ftp_ssl_errors() as e:
                if attempt < max_retries:
                    logger.warning(f"⚠️ Upload attempt {attempt + 1} failed: {e}")
                    # Probe remote size to decide whether to resume, restart, or shortcut.
                    try:
                        with self.get_ftp_client(timeout=5) as ftp_check:
                            remote_size = self._probe_remote_size(ftp_check, remote_path)
                            if remote_size is not None:
                                if remote_size == filesize:
                                    if attempted_transfer:
                                        logger.info(
                                            f"✅ Uploaded {remote_path} ({filesize // 1024}KB, verified remotely)"
                                        )
                                        self.last_size_verified = True
                                        return True
                                    # Same-size remote file but we haven't actually
                                    # transferred anything yet this run (e.g. the
                                    # attempt-0 delete failed silently) — don't trust
                                    # a stale file; restart the transfer from zero.
                                    self._delete_remote_quiet(ftp_check, remote_path)
                                    uploaded_bytes = 0
                                elif remote_size > filesize:
                                    # Impossible state; restart from zero.
                                    self._delete_remote_quiet(ftp_check, remote_path)
                                    uploaded_bytes = 0
                                else:
                                    uploaded_bytes = remote_size
                    except _ftp_ssl_errors():
                        pass
                    delay = self._backoff_delay(attempt)
                    logger.info(f"   Retrying in {delay:.1f}s...")
                    sleep(delay)
                else:
                    logger.error(f"Upload failed: {e}")
                    return False
        return False

    def download_file(
        self, remote_path: str, local_path: str, timeout: float | None = None, progress_callback=None
    ) -> bool:
        """Download a file via FTPS into a temp sibling, then atomically replace
        ``local_path``. A dropped/failed transfer therefore never truncates or
        corrupts an existing file at ``local_path``.

        After RETR, probe remote SIZE and compare to bytes written. Bambu's FTPS
        data channel skips TLS close-notify, so retrbinary can return after a
        truncated transfer; size mismatch must fail without replacing the
        destination (mirrors upload_file's post-STOR verification).
        """
        if _has_command_injection_chars(remote_path):
            logger.error(f"Download failed: unsafe remote path {remote_path!r}")
            return False
        import tempfile

        directory = os.path.dirname(os.path.abspath(local_path)) or "."
        partial_fd: int | None
        partial_fd, partial_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(local_path) or 'download'}.", suffix=".part", dir=directory
        )
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp, os.fdopen(partial_fd, "wb") as f:
                partial_fd = None  # ownership transferred to the file object
                ftp.retrbinary(f"RETR {remote_path}", f.write, blocksize=1048576)
                # Flush before sizing so getsize reflects all written bytes.
                f.flush()
                remote_size = self._probe_remote_size(ftp, remote_path)

            written = os.path.getsize(partial_path)
            if remote_size is None:
                # Server doesn't support SIZE; don't invent a new failure mode.
                logger.warning(f"⚠️ Could not verify remote size for {remote_path}; assuming download succeeded.")
                self.last_size_verified = False
            elif written != remote_size:
                logger.error(f"Download failed: size mismatch (local {written}, remote {remote_size})")
                with contextlib.suppress(OSError):
                    os.remove(partial_path)
                return False

            os.replace(partial_path, local_path)
            if remote_size is not None:
                self.last_size_verified = True
            return True
        except _ftp_ssl_os_errors() as e:
            logger.error(f"Download failed: {e}")
            if partial_fd is not None:  # pragma: no cover -- fd not yet transferred
                with contextlib.suppress(OSError):
                    os.close(partial_fd)
            with contextlib.suppress(OSError):
                os.remove(partial_path)
            return False

    def delete_file(self, remote_path: str, timeout: float | None = None) -> bool:
        """Delete a file from the printer via FTPS."""
        if _has_command_injection_chars(remote_path):
            logger.error(f"Delete failed: unsafe remote path {remote_path!r}")
            return False
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
                ftp.delete(remote_path)
            return True
        except _ftp_ssl_errors() as e:
            logger.error(f"Delete failed: {e}")
            return False

    def list_files(self, remote_dir: str = PRINTER_MODEL_DIR, timeout: float | None = None) -> list | None:
        """List files in a remote directory via FTPS."""
        if _has_command_injection_chars(remote_dir):
            logger.error(f"List files failed: unsafe remote directory {remote_dir!r}")
            return None
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
                return ftp.nlst(remote_dir)
        except _ftp_ssl_errors() as e:
            logger.error(f"List files failed: {e}")
            return None

    def get_version(self, timeout: float | None = 5.0, retries: int = 1) -> list | None:
        """Get version info via MQTT."""
        return mqtt_protocol.get_version(self, timeout=timeout, retries=retries)


def _build_printer_from_context(ctx: Any, *, access_code_loader=None) -> BambuPrinter:
    """Construct a ``BambuPrinter`` from a ``RuntimeContext`` (no process lookup)."""
    from bambu_cli.config import load_access_code
    from bambu_cli.tlspin import normalize_fingerprint

    _load = access_code_loader if access_code_loader is not None else load_access_code
    settings = ctx.settings
    simulation_mode = bool(ctx.simulation)
    return BambuPrinter(
        ip=settings.printer_ip,
        serial=settings.serial,
        access_code="" if simulation_mode else _load(),
        insecure_tls=settings.insecure_tls,
        cert_fingerprint=normalize_fingerprint(settings.cert_fingerprint),
        simulation_mode=simulation_mode,
        mqtt_port=settings.mqtt_port,
    )


def _default_printer_factory(ctx: Any) -> BambuPrinter:
    """Default factory installed on ``RuntimeContext``.

    The process-current context goes through ``get_printer()`` so tests that
    patch that name keep working. A detached context is built from *ctx*
    itself so library callers do not pick up a different process-wide context.
    """
    from bambu_cli.context import get_current

    if get_current() is ctx:
        return get_printer()
    return _build_printer_from_context(ctx)


def get_printer(*, access_code_loader=None) -> BambuPrinter:
    """Factory: build a BambuPrinter from the active run's settings.

    ``access_code_loader`` defaults to ``config.load_access_code``; tests may
    inject a fake instead of patching module globals. Simulation mode never
    talks to a real printer, so it must not require credentials.
    """
    from bambu_cli.context import get_current

    return _build_printer_from_context(get_current(), access_code_loader=access_code_loader)


set_printer_factory(_default_printer_factory)
