import contextlib
import logging
import os
import re
import secrets
import ssl
import threading
import time
from typing import Any
from urllib.parse import quote

from bambu_cli.constants import (
    EXIT_NETWORK_ERROR,
    FTP_MODEL_DIR,
    FTP_ROOT_DIR,
    MODEL_URL_SCHEME,
    PRINTER_MODEL_DIR,
    ROOT_URL_SCHEME,
)
from bambu_cli.context import set_printer_factory
from bambu_cli.errors import AuthError, BambuError, NetworkError, UploadError
from bambu_cli.fsutil import _has_command_injection_chars
from bambu_cli.protocols import mqtt as mqtt_protocol
from bambu_cli.tlspin import classify_tls_error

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


# Uploads land under this name first and are renamed onto the real name once
# the size checks out, so a failed transfer never touches an existing file.
UPLOAD_TEMP_PREFIX = "plate-upload-"
UPLOAD_TEMP_SUFFIX = ".part"
# Where the old file waits while the new one takes its name, on a printer that
# will not rename onto an existing file. Deliberately not hidden from ``files``:
# if one is ever left behind, it is somebody's file.
UPLOAD_ASIDE_PREFIX = "plate-replaced-"

# FTP replies that mean "the server will not do this command" (as opposed to
# a full disk or a lost login), so a plain upload under the final name may
# still work.
_COMMAND_REFUSED_CODES = frozenset({"500", "501", "502", "503", "504", "550", "553"})


def is_upload_temp_name(name: str) -> bool:
    """True for the temporary names ``upload_file`` writes before the rename."""
    base = name.rsplit("/", 1)[-1]
    return base.startswith(UPLOAD_TEMP_PREFIX)


class _TempUploadUnsupported(Exception):
    """The printer refused the temporary-name upload or the rename."""


def _basename(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def _parse_list_line(line: str) -> tuple[str, int] | None:
    """(name, size) from one LIST line (Unix or DOS style), else None."""
    text = line.rstrip("\r\n")
    parts = text.split(None, 8)
    if len(parts) >= 9 and parts[4].isdigit():
        return parts[8], int(parts[4])
    parts = text.split(None, 3)
    if len(parts) == 4 and parts[2].isdigit():
        return parts[3], int(parts[2])
    return None


def _ftp_listing_errors() -> tuple[type[BaseException], ...]:
    return _ftp_size_errors() + (AttributeError,)


def _cleanup_partial_download(partial_fd: int | None, partial_path: str) -> None:
    if partial_fd is not None:
        with contextlib.suppress(OSError):
            os.close(partial_fd)
    with contextlib.suppress(OSError):
        os.remove(partial_path)


def _is_rest_perm_error(exc: BaseException) -> bool:
    """True when an FTPS 5xx permanent error looks like a rejection of REST."""
    msg = str(exc).strip()
    if msg.startswith("530"):
        return False
    return msg[:3] in {"500", "501", "502", "504"} or re.search(r"\brest\b", msg, re.IGNORECASE) is not None


_MISSING_DIR_WORDS = re.compile(
    r"no such|not found|does not exist|doesn't exist|not exist|cannot find|can't find|unknown directory",
    re.IGNORECASE,
)


def _is_missing_directory_reply(exc: BaseException) -> bool:
    """True for a 550 that says "this directory is not there".

    A bare ``550`` carries no text and is how the A1 generation answers. A 550
    that names a permission or any other cause says nothing about the layout.
    """
    msg = str(exc).strip()
    if not msg.startswith("550"):
        return False
    text = msg[3:].strip(" -:")
    return text == "" or _MISSING_DIR_WORDS.search(text) is not None


def _ftps_perm_error(exc: BaseException, *, operation: str, cls: type[BambuError]) -> BambuError:
    """Translate permanent FTPS replies (530 auth, 550 permission, etc.) into structured errors."""
    cause = str(exc).strip() or type(exc).__name__
    if cause.startswith("530"):
        return AuthError(
            f"{operation} failed: printer rejected FTPS login ({cause}). "
            "Check your access code in config.json or run `plate doctor`.",
            exit_code=EXIT_NETWORK_ERROR,
            detail={"transport": "ftps", "ftp_code": 530, "cause": cause},
            next_command=["doctor"],
        )
    return cls(
        f"{operation} failed: {cause}",
        exit_code=EXIT_NETWORK_ERROR,
        detail={"transport": "ftps", "cause": cause},
    )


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
        self.last_upload_error: str | None = None
        self.last_upload_attempts: int = 0
        # Whether the last upload replaced a file of the same name: True,
        # False, or None when the printer could not say.
        self.last_upload_replaced: bool | None = None
        # Set once the printer has refused the temporary-name upload or the
        # rename; later uploads on this instance go straight to the final name.
        self._temp_upload_unsupported = False
        # Printer-side storage layout: the X1/P1 family keeps files under
        # "/model/", the A1 generation in the FTP root ("/"). Detected lazily
        # on first use (an NLST probe) and cached for the process lifetime.
        # None = not yet probed; simulation mode always reports the classic
        # layout without any network access.
        self._storage_layout: str | None = None

    def storage_layout(self, timeout: float | None = None, ftp: Any = None) -> str:
        """The printer's FTPS storage directory: "/model/" or "/".

        Probed once per printer instance: ``NLST /model/`` fails with a
        permanent 550 on the A1 generation (no such directory), and succeeds
        on the X1/P1 family. Detection is runtime, not by printer model, so
        unknown models and future firmware reshuffles keep working. The probe
        is a read-only directory listing. Pass an already-open FTP session as
        ``ftp`` to probe on it instead of opening a second connection. A probe
        that fails for a *transient* reason (network, TLS) must not pin the
        layout, so it is retried on the next call; only a "no such directory"
        reply is cached as the root layout.
        """
        if self.simulation_mode:
            return FTP_MODEL_DIR
        if self._storage_layout is not None:
            return self._storage_layout

        import ftplib

        def probe(session):
            try:
                session.nlst(FTP_MODEL_DIR)
            except ftplib.error_perm as e:
                # A "no such directory" answer (bare 550 or one that says the
                # directory is missing) = no /model/ on this firmware (A1
                # generation). A permission or other 5xx/4xx reply is not
                # evidence about the layout and must not be cached.
                if _is_missing_directory_reply(e) or self._root_listing_lacks_model(session, e):
                    logger.info("Printer keeps files in the FTP root (no /model/ directory; A1-style layout).")
                    self._storage_layout = FTP_ROOT_DIR
                    return self._storage_layout
                raise
            self._storage_layout = FTP_MODEL_DIR
            return self._storage_layout

        if ftp is not None:
            return probe(ftp)
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as session:
                try:
                    return probe(session)
                except ftplib.error_perm as e:
                    logger.debug(f"Storage layout probe failed ({e}); assuming {FTP_MODEL_DIR} for this call.")
                    return FTP_MODEL_DIR
        except ftplib.error_perm as e:
            exc = _ftps_perm_error(e, operation="Storage layout probe", cls=NetworkError)
            logger.error(str(exc))
            raise exc from e
        except _ftp_ssl_errors() as e:
            tls_err = classify_tls_error(e, transport="ftps", during_connect=True)
            if tls_err is not None:
                raise tls_err from e
            # Transient failure: answer with the classic layout for this call
            # but leave the cache unset so the next call probes again.
            logger.debug(f"Storage layout probe failed ({e}); assuming {FTP_MODEL_DIR} for this call.")
            return FTP_MODEL_DIR

    @staticmethod
    def _root_listing_lacks_model(session, exc: BaseException) -> bool:
        """For a 550 that does not say "no such directory": True when the FTP
        root lists entries and none of them is ``model``. Any other outcome
        (no listing, or ``model`` is there) is not evidence about the layout."""
        if not str(exc).strip().startswith("550"):
            return False
        try:
            names = [_basename(str(n)) for n in session.nlst(FTP_ROOT_DIR)]
        except _ftp_listing_errors():
            return False
        return bool(names) and "model" not in names

    def remote_file_path(self, filename: str, timeout: float | None = None) -> str:
        """Full FTPS path for ``filename`` under the printer's storage layout."""
        return f"{self.storage_layout(timeout=timeout)}{filename}"

    def print_url(self, filename: str, timeout: float | None = None, model: Any = None) -> str:
        """The url field project_file expects for ``filename`` on this printer.

        Mirrors what ``generate_print_payload`` derives from the printer-model
        row, corrected by the storage layout actually detected on the printer:

        - Root layout (A1 generation): ``ftp:///<name>`` — with the *raw*
          filename. Verified against a live A1 (firmware 01.05.00.00). The A1
          takes the ftp url path *literally* — it never decodes ``%20``, so an
          encoded space makes the firmware look for a file that does not exist
          (print_error 0x0500C010, "file not found", seen live after an
          otherwise accepted project_file). ``_safe_remote_name`` already
          guarantees the name holds no controls, separators or quotes, so the
          raw form cannot smuggle anything into the JSON payload.
        - ``/model/`` layout, sdcard-url model (X1/P1):
          ``file:///sdcard/model/<name>`` percent-encoded (the shipped,
          working form there).
        - ``/model/`` layout, ftp-url model (2025 printers): their
          ``ftp:///model/<name>`` form, exactly as the model table derives.
        """
        if self.storage_layout(timeout=timeout) == FTP_ROOT_DIR:
            return f"{ROOT_URL_SCHEME}{filename}"
        encoded = quote(filename, safe="")
        if model is not None and not model.sdcard_url:
            return f"ftp://{PRINTER_MODEL_DIR}{encoded}"
        return f"{MODEL_URL_SCHEME}{encoded}"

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
        self,
        timeout: float | None = None,
        retries: int = 2,
        *,
        require_complete: bool = True,
        fresh: bool = False,
    ) -> dict[str, Any] | None:
        """Get the printer status via MQTT.

        Returns a merged, complete state snapshot. Pass ``require_complete=False``
        to accept the first report-topic message instead, for liveness probes
        that do not read individual fields. Pass ``fresh=True`` before acting on
        the state: a held session then waits for a new report instead of
        answering from its cache, and returns None if none arrives.
        """
        return mqtt_protocol.get_status(
            self, timeout=timeout, retries=retries, require_complete=require_complete, fresh=fresh
        )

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

    def _listing_entry(self, ftp, remote_path: str) -> tuple[bool, int | None] | None:
        """(exists, size) for ``remote_path`` from a directory listing.

        Tries MLSD, then LIST, then NLST (which has names only, so no size).
        None when none gives a usable listing, so callers can tell "not there"
        from "cannot tell". An empty listing counts as unusable.
        """
        directory, _, name = remote_path.rpartition("/")
        if not directory and remote_path.startswith("/"):
            directory = "/"
        if not name:
            return None
        try:
            entries = list(ftp.mlsd(directory or ".", facts=["size", "type"]))
            sizes = {}
            for entry_name, facts in entries:
                size_text = facts.get("size") if isinstance(facts, dict) else None
                sizes[str(entry_name)] = int(size_text) if size_text is not None and str(size_text).isdigit() else None
            if sizes:
                return (name in sizes, sizes.get(name))
        except _ftp_listing_errors():
            pass
        try:
            lines: list[str] = []
            ftp.retrlines(f"LIST {directory}" if directory else "LIST", lines.append)
            parsed = [_parse_list_line(line) for line in lines if isinstance(line, str)]
            found = dict(item for item in parsed if item)
            if found:
                return (name in found, found.get(name))
        except _ftp_listing_errors():
            pass
        try:
            names = [_basename(str(n)) for n in ftp.nlst(directory or ".")]
            if names:
                return (name in names, None)
        except _ftp_listing_errors():
            pass
        return None

    def _probe_remote_size(self, ftp, remote_path: str) -> int | None:
        """Best-effort remote file size: SIZE first, then a directory listing.

        Returns None when the printer answers neither.
        """
        try:
            size = ftp.size(remote_path)
            if size is not None:
                return int(size)
        except _ftp_size_errors():
            pass
        entry = self._listing_entry(ftp, remote_path)
        if entry is not None and entry[0]:
            return entry[1]
        return None

    def _remote_exists(self, ftp, remote_path: str) -> bool | None:
        """True/False when the printer can say whether the file exists, else None."""
        # A refused SIZE alone proves nothing: a bare 550 is also how a printer
        # answers "no such directory", so only a listing can say "not there".
        try:
            if ftp.size(remote_path) is not None:
                return True
        except _ftp_size_errors():
            pass
        entry = self._listing_entry(ftp, remote_path)
        return entry[0] if entry is not None else None

    def remote_file_exists(self, remote_path: str, timeout: float | None = None) -> bool | None:
        """Whether ``remote_path`` exists on the printer (None = cannot tell).

        Opens its own FTPS session. Network and TLS errors propagate.
        """
        if _has_command_injection_chars(remote_path):
            return None
        with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
            return self._remote_exists(ftp, remote_path)

    def _backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with jitter, in seconds."""
        base = min(5 * (2**attempt), 30)
        return base + secrets.SystemRandom().uniform(0, base * 0.25)

    def _delete_remote_quiet(self, ftp, remote_path: str) -> None:
        try:
            ftp.delete(remote_path)
        except _ftp_ssl_os_errors():
            pass

    def _delete_aside(self, ftp, aside: str) -> None:
        """Drop the replaced file; say so when it stays behind under its temporary name."""
        try:
            ftp.delete(aside)
        except _ftp_ssl_os_errors() as exc:
            logger.warning(f"⚠️ The replaced file is still on the printer as {aside} ({exc}).")

    def _cleanup_cut_overwrite(self, remote_path: str, old_size: int | None, timeout: float | None) -> None:
        """After a direct upload that broke before its first block was confirmed.

        The printer may have emptied the old file already, or never have opened
        it. An unchanged size means it is still the old file; anything else is a
        partial file that must not be left where it could be printed.
        """
        try:
            with self.get_ftp_client(timeout=min(timeout or self.ftps_timeout, 10.0)) as ftp:
                size = self._probe_remote_size(ftp, remote_path)
                if size is not None and size == old_size:
                    return
                if size is not None and (old_size is not None or self.last_upload_replaced is False):
                    ftp.delete(remote_path)
                    return
        except Exception as exc:  # noqa: BLE001 -- cleanup must not mask the real error
            logger.debug(f"Could not check {remote_path} on the printer: {exc}")
        logger.warning(f"⚠️ {remote_path} on the printer may be incomplete. Do not print it; upload it again.")

    def _cleanup_remote(self, remote_path: str, timeout: float | None) -> None:
        """Best-effort delete on a fresh short-lived session (the upload's own
        control channel may be mid-transfer or dead). Never raises."""
        try:
            with self.get_ftp_client(timeout=min(timeout or self.ftps_timeout, 10.0)) as ftp:
                self._delete_remote_quiet(ftp, remote_path)
        except Exception as exc:  # noqa: BLE001 -- cleanup must not mask the real error
            logger.debug(f"Could not remove {remote_path} from the printer: {exc}")

    def _put_back(self, aside: str, remote_path: str, timeout: float | None) -> None:
        """Give the old file its name back after an upload that did not finish.

        Only a second Ctrl-C escapes, after the message that names the file.
        """
        try:
            with self.get_ftp_client(timeout=min(timeout or self.ftps_timeout, 10.0)) as ftp:
                ftp.rename(aside, remote_path)
        except BaseException as exc:  # noqa: BLE001 -- must not mask the real error
            reason = exc if str(exc) else type(exc).__name__
            logger.warning(f"⚠️ The file that was being replaced may still be on the printer as {aside} ({reason}).")
            if not isinstance(exc, Exception):
                raise

    @staticmethod
    def _temp_remote_path(remote_path: str) -> str:
        directory = remote_path.rpartition("/")[0]
        prefix = f"{directory}/" if "/" in remote_path else ""
        return f"{prefix}{UPLOAD_TEMP_PREFIX}{secrets.token_hex(6)}{UPLOAD_TEMP_SUFFIX}"

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        timeout: float | None = None,
        progress_callback=None,
        on_resume=None,
        sleep=None,
    ) -> bool:
        """Upload a file via FTPS as a verified state machine.

        The bytes go to a temporary name next to ``remote_path``. Once the
        size checks out, the temporary file is renamed onto the final name, so
        a failed or interrupted transfer never damages an existing file. If
        the printer refuses the temporary name or the rename, the upload falls
        back to writing the final name directly (remembered for this printer
        instance); only then can a connection lost mid-transfer cost the old file.

        Sets ``last_size_verified`` (None until checked), ``last_upload_replaced``
        and ``last_upload_error``.
        """
        sleep = sleep or time.sleep
        self.last_upload_error = None
        self.last_upload_attempts = 0
        self.last_size_verified = None
        self.last_upload_replaced = None
        if _has_command_injection_chars(remote_path):
            self.last_upload_error = f"unsafe remote path {remote_path!r}"
            logger.error(f"Upload failed: unsafe remote path {remote_path!r}")
            return False
        if not self._temp_upload_unsupported:
            try:
                return self._upload_attempts(
                    local_path,
                    remote_path,
                    self._temp_remote_path(remote_path),
                    timeout,
                    progress_callback,
                    on_resume,
                    sleep,
                    probe_existing=True,
                )
            except _TempUploadUnsupported as why:
                logger.warning(f"Printer does not accept a temporary upload name ({why}); uploading directly instead.")
                self._temp_upload_unsupported = True
                if on_resume:
                    on_resume(0)
        return self._upload_attempts(
            local_path,
            remote_path,
            None,
            timeout,
            progress_callback,
            on_resume,
            sleep,
            probe_existing=self.last_upload_replaced is None,
        )

    def _upload_attempts(
        self,
        local_path: str,
        remote_path: str,
        temp_path: str | None,
        timeout: float | None,
        progress_callback,
        on_resume,
        sleep,
        *,
        probe_existing: bool,
    ) -> bool:
        """One pass of the retry loop. ``temp_path`` None = write ``remote_path`` directly."""
        import ftplib

        work = temp_path or remote_path
        filesize = os.path.getsize(local_path)
        max_retries = 3
        uploaded_bytes = 0
        attempted_transfer = False
        rest_supported = True
        transfer_done = False  # every byte is in ``work``
        rename_sent = False  # RNFR/RNTO was issued on some connection
        aside: list[str] = []  # where the old file was moved, once it was
        sent_any = False  # a data block really left this machine
        maybe_opened = False  # the printer may have started writing ``work``
        old_size: int | None = None  # what a direct upload is about to overwrite
        finished = False
        skip_cleanup = False

        def _count(block):
            nonlocal sent_any
            sent_any = True
            if progress_callback is not None:
                progress_callback(block)

        try:
            for attempt in range(max_retries + 1):
                try:
                    with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
                        if attempt == 0 and probe_existing:
                            self.last_upload_replaced = self._remote_exists(ftp, remote_path)
                        if not transfer_done:
                            with open(local_path, "rb") as f:
                                if uploaded_bytes > 0:
                                    logger.info(f"🔄 Resuming from {uploaded_bytes // 1024}KB...")
                                    f.seek(uploaded_bytes)
                                if attempt > 0 and on_resume:
                                    on_resume(uploaded_bytes)
                                overwriting = temp_path is None and self.last_upload_replaced is not False
                                if overwriting and not attempted_transfer:
                                    old_size = self._probe_remote_size(ftp, remote_path)
                                attempted_transfer = True
                                opened_before, maybe_opened = maybe_opened, True
                                try:
                                    ftp.storbinary(
                                        f"STOR {work}",
                                        f,
                                        blocksize=1048576,
                                        rest=uploaded_bytes if uploaded_bytes > 0 else None,
                                        callback=_count,
                                    )
                                except ftplib.error_perm as e:
                                    if not sent_any:
                                        maybe_opened = opened_before  # this STOR was refused
                                    if uploaded_bytes > 0 and _is_rest_perm_error(e):
                                        logger.warning(
                                            f"⚠️ Printer rejected FTPS resume ({e}); restarting upload from byte 0..."
                                        )
                                        rest_supported = False
                                        self._delete_remote_quiet(ftp, work)
                                        uploaded_bytes = 0
                                        if on_resume:
                                            on_resume(0)
                                        f.seek(0)
                                        ftp.storbinary(
                                            f"STOR {work}",
                                            f,
                                            blocksize=1048576,
                                            rest=None,
                                            callback=_count,
                                        )
                                    else:
                                        raise
                            transfer_done = True

                        # Transfer completed without raising; verify before trusting it.
                        remote_size = self._probe_remote_size(ftp, work)
                        if remote_size is None and rename_sent:
                            # An earlier connection may have lost the rename reply
                            # after the rename happened: the temporary name is gone
                            # and the final name holds the full file.
                            landed = self._probe_remote_size(ftp, remote_path)
                            if landed == filesize:
                                for old in aside:
                                    self._delete_aside(ftp, old)
                                self.last_size_verified = True
                                self.last_upload_error = None
                                finished = True
                                return True
                        if remote_size is None:
                            # SIZE and listings both unavailable after a successful STOR.
                            # Don't turn flaky SIZE support into a new failure mode, but
                            # say so: callers must not treat the file as proven.
                            logger.warning(
                                f"⚠️ Could not verify remote size for {remote_path}; "
                                "assuming upload succeeded. The file is not proven complete."
                            )
                            self.last_size_verified = False
                        elif remote_size == filesize:
                            self.last_size_verified = True
                        else:
                            # Sizes disagree even though STOR didn't raise; treat as a failed
                            # attempt and retry rather than declaring success on garbage data.
                            logger.warning(
                                f"⚠️ Upload attempt {attempt + 1} failed: size mismatch "
                                f"(remote {remote_size}, expected {filesize})"
                            )
                            transfer_done = False
                            if remote_size < filesize and rest_supported:
                                uploaded_bytes = remote_size
                            else:
                                # Impossible state (remote larger than local) or REST unsupported; restart from zero.
                                self._delete_remote_quiet(ftp, work)
                                uploaded_bytes = 0
                            if attempt < max_retries:
                                delay = self._backoff_delay(attempt)
                                logger.info(f"   Retrying in {delay:.1f}s...")
                                sleep(delay)
                                continue
                            self.last_upload_attempts = attempt + 1
                            self.last_upload_error = f"size mismatch (remote {remote_size}, expected {filesize})"
                            self.last_size_verified = False
                            logger.error(f"Upload failed: size mismatch after {max_retries + 1} attempts")
                            return False

                        if temp_path is not None:
                            rename_sent = True
                            self._finish_rename(ftp, temp_path, remote_path, aside)
                        self.last_upload_error = None
                        finished = True
                        return True
                except _TempUploadUnsupported:
                    raise
                except ftplib.error_perm as e:
                    # Permanent errors (530 bad access code, 550 permission denied)
                    # will not succeed on retry; fail fast with a structured error.
                    self.last_upload_attempts = attempt + 1
                    self.last_upload_error = str(e)
                    exc = _ftps_perm_error(e, operation="Upload", cls=UploadError)
                    if isinstance(exc, AuthError):
                        skip_cleanup = True
                    elif (
                        temp_path is not None
                        and not transfer_done
                        and uploaded_bytes == 0
                        and not sent_any
                        and str(e).strip()[:3] in _COMMAND_REFUSED_CODES
                    ):
                        raise _TempUploadUnsupported(str(e).strip() or "STOR refused") from e
                    logger.error(str(exc))
                    raise exc from e
                except _ftp_ssl_errors() as e:
                    self.last_upload_attempts = attempt + 1
                    self.last_upload_error = str(e)
                    tls_err = classify_tls_error(e, transport="ftps", during_connect=not attempted_transfer)
                    if tls_err is not None:
                        skip_cleanup = True
                        raise tls_err from e
                    if attempt < max_retries:
                        logger.warning(f"⚠️ Upload attempt {attempt + 1} failed: {e}")
                        # Probe remote size to decide whether to resume, restart, or shortcut.
                        try:
                            probe_timeout = min(timeout or self.ftps_timeout, self.ftps_timeout)
                            with self.get_ftp_client(timeout=probe_timeout) as ftp_check:
                                remote_size = self._probe_remote_size(ftp_check, work)
                                if temp_path is None and not sent_any:
                                    # Whatever has the final name now is the old file:
                                    # do not trust it, resume onto it or delete it.
                                    uploaded_bytes = 0
                                elif remote_size is not None:
                                    if remote_size == filesize:
                                        if attempted_transfer:
                                            if temp_path is None:
                                                logger.info(
                                                    f"✅ Uploaded {remote_path} ({filesize // 1024}KB, verified remotely)"
                                                )
                                                self.last_size_verified = True
                                                self.last_upload_error = None
                                                finished = True
                                                return True
                                            # All bytes are in the temporary file; the
                                            # next connection renames it.
                                            transfer_done = True
                                            continue
                                        # Same-size remote file but we haven't actually
                                        # transferred anything yet this run: don't trust
                                        # a stale file; restart the transfer from zero.
                                        self._delete_remote_quiet(ftp_check, work)
                                        uploaded_bytes = 0
                                    elif remote_size > filesize:
                                        # Impossible state; restart from zero.
                                        self._delete_remote_quiet(ftp_check, work)
                                        uploaded_bytes = 0
                                        transfer_done = False
                                    else:
                                        transfer_done = False
                                        if rest_supported:
                                            uploaded_bytes = remote_size
                                        else:
                                            self._delete_remote_quiet(ftp_check, work)
                                            uploaded_bytes = 0
                        except _ftp_ssl_errors() as probe_exc:
                            probe_tls = classify_tls_error(probe_exc, transport="ftps", during_connect=True)
                            if probe_tls is not None:
                                skip_cleanup = True
                                raise probe_tls from probe_exc
                        delay = self._backoff_delay(attempt)
                        logger.info(f"   Retrying in {delay:.1f}s...")
                        sleep(delay)
                        continue
                    logger.error(f"Upload failed: {e}")
            return False
        finally:
            try:
                if not finished and aside:
                    self._put_back(aside[0], remote_path, timeout)
            finally:
                if not finished and attempted_transfer and not skip_cleanup:
                    if temp_path is not None or sent_any:
                        self._cleanup_remote(work, timeout)
                    elif maybe_opened:
                        self._cleanup_cut_overwrite(work, old_size, timeout)

    def _finish_rename(self, ftp, temp_path: str, remote_path: str, aside: list[str]) -> None:
        """Move the finished temporary file onto its final name.

        A printer that will not rename onto an existing file gets the old file
        moved aside first (recorded in ``aside`` before it is asked, so an
        interruption can put it back) and deleted only after the new one has the
        name. Raises ``_TempUploadUnsupported`` when renaming does not work.
        """
        import ftplib

        def rename(source: str, target: str) -> ftplib.error_perm | None:
            try:
                ftp.rename(source, target)
            except ftplib.error_perm as e:
                if str(e).strip().startswith("530"):
                    raise
                return e
            return None

        refused = rename(temp_path, remote_path)
        if refused is not None and self.last_upload_replaced is not False:
            directory = remote_path.rpartition("/")[0]
            prefix = f"{directory}/" if "/" in remote_path else ""
            name = f"{UPLOAD_ASIDE_PREFIX}{secrets.token_hex(3)}-{remote_path.rpartition('/')[2]}"
            first_try = not aside
            if first_try:
                aside.append(prefix + name)
            if rename(remote_path, aside[0]) is None:
                refused = rename(temp_path, remote_path)
            elif first_try:
                aside.clear()  # refused: the old file still has its name
        if refused is not None:
            raise _TempUploadUnsupported(str(refused).strip() or "rename refused")
        for old in aside:
            self._delete_aside(ftp, old)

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
        started_transfer = False
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp, os.fdopen(partial_fd, "wb") as f:
                partial_fd = None  # ownership transferred to the file object
                started_transfer = True
                if progress_callback is not None:

                    def _write_chunk(chunk: bytes) -> None:
                        f.write(chunk)
                        progress_callback(len(chunk))

                    ftp.retrbinary(f"RETR {remote_path}", _write_chunk, blocksize=1048576)
                else:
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
        except BambuError:
            _cleanup_partial_download(partial_fd, partial_path)
            raise
        except _ftp_ssl_os_errors() as e:
            _cleanup_partial_download(partial_fd, partial_path)
            tls_err = classify_tls_error(e, transport="ftps", during_connect=not started_transfer)
            if tls_err is not None:
                raise tls_err from e
            logger.error(f"Download failed: {e}")
            return False
        except BaseException:
            _cleanup_partial_download(partial_fd, partial_path)
            raise

    def delete_file(self, remote_path: str, timeout: float | None = None) -> bool:
        """Delete a file from the printer via FTPS."""
        import ftplib

        if _has_command_injection_chars(remote_path):
            logger.error(f"Delete failed: unsafe remote path {remote_path!r}")
            return False
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
                ftp.delete(remote_path)
            return True
        except ftplib.error_perm as e:
            exc = _ftps_perm_error(e, operation="Delete", cls=NetworkError)
            logger.error(str(exc))
            raise exc from e
        except _ftp_ssl_errors() as e:
            tls_err = classify_tls_error(e, transport="ftps", during_connect=True)
            if tls_err is not None:
                raise tls_err from e
            logger.error(f"Delete failed: {e}")
            return False

    def list_files(self, remote_dir: str = PRINTER_MODEL_DIR, timeout: float | None = None) -> list | None:
        """List files in a remote directory via FTPS."""
        import ftplib

        if _has_command_injection_chars(remote_dir):
            logger.error(f"List files failed: unsafe remote directory {remote_dir!r}")
            return None
        try:
            with self.get_ftp_client(timeout=timeout or self.ftps_timeout) as ftp:
                return ftp.nlst(remote_dir)
        except ftplib.error_perm as e:
            exc = _ftps_perm_error(e, operation="List files", cls=NetworkError)
            logger.error(str(exc))
            raise exc from e
        except _ftp_ssl_errors() as e:
            tls_err = classify_tls_error(e, transport="ftps", during_connect=True)
            if tls_err is not None:
                raise tls_err from e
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
