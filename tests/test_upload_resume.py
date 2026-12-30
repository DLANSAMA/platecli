"""Regression tests for BambuPrinter.upload_file's verified state machine.

Covers the (fresh|probe) -> (resume|restart) -> transfer -> verify phases,
including the fix for the stale-file shortcut (a same-size remote file must
not be trusted as "success" unless this run actually attempted a transfer).
"""

import ftplib
import os

import pytest

from bambu_cli.printer import UPLOAD_TEMP_PREFIX, BambuPrinter


class FakeFTP:
    """Records commands/args; failures and sizes are scripted per-call."""

    def __init__(self, size_script=None, storbinary_script=None, final_size=None, rename_script=None):
        self.calls = []
        self.deleted = []
        self.stor_calls = []
        self.renamed = []
        # SIZE of the final name (None = no such file). The size script drives
        # the temporary upload name, which is what the transfer is checked on.
        self.final_size = final_size
        self._rename_script = list(rename_script or [])
        # size_script / storbinary_script: list of values/exceptions consumed
        # in order; a callable is invoked with no args, an Exception instance
        # (or class) is raised, anything else is returned as-is.
        self._size_script = list(size_script or [])
        self._stor_script = list(storbinary_script or [])

    def _consume(self, script, default):
        if not script:
            return default
        item = script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, type) and issubclass(item, BaseException):
            raise item("scripted failure")
        return item

    def delete(self, path):
        self.deleted.append(path)

    def size(self, path):
        self.calls.append(("size", path))
        if UPLOAD_TEMP_PREFIX not in path:
            if self.final_size is None:
                raise ftplib.error_perm("550 No such file")
            return self.final_size
        return self._consume(self._size_script, None)

    def rename(self, src, dst):
        self.renamed.append((src, dst))
        self._consume(self._rename_script, None)

    def nlst(self, path=None):
        return ["other.3mf"]  # a listing that does not hold the target

    def mlsd(self, path=None, facts=()):
        raise ftplib.error_perm("500 MLSD not understood")

    def retrlines(self, cmd, callback=None):
        raise ftplib.error_perm("500 LIST not understood")

    def storbinary(self, command, fp, blocksize=8192, rest=None, callback=None):
        _, _, remote_path = command.partition(" ")
        offset = fp.tell()
        self.stor_calls.append({"remote_path": remote_path, "rest": rest, "offset": offset})
        self.calls.append(("storbinary", remote_path, rest))
        result = self._consume(self._stor_script, None)
        if callback:
            fp.seek(0, os.SEEK_END)
            fp.seek(offset)
            data = fp.read()
            if data:
                callback(data)
        return result

    def quit(self):
        pass

    def close(self):
        pass


class FakeFTPFactory:
    """Yields a sequence of FakeFTP instances, one per get_ftp_client() call.

    If exhausted, keeps returning the last instance (mirrors a printer that
    stays reachable across many retries without needing an explicit entry
    for every single connection attempt).
    """

    def __init__(self, ftps):
        self._ftps = list(ftps)
        self._last = None
        self.instances = []

    def __call__(self, printer, timeout=60):
        if self._ftps:
            self._last = self._ftps.pop(0)
        self.instances.append(self._last)
        return self._last


def make_printer():
    return BambuPrinter(ip="127.0.0.1", serial="SN", access_code="12345678")


@pytest.fixture
def local_file(tmp_path):
    def _make(size=2048, byte=b"\xab"):
        path = tmp_path / "job.gcode"
        path.write_bytes(byte * size)
        return str(path)

    return _make


@pytest.fixture
def sleeps():
    calls = []

    def _sleep(delay):
        calls.append(delay)

    return calls, _sleep


def _patch_ftp(monkeypatch, factory):
    monkeypatch.setattr("bambu_cli.protocols.ftps._create_raw_ftp", factory)


def test_clean_success_with_size_verified(monkeypatch, local_file):
    path = local_file(2048)
    ftp = FakeFTP(size_script=[2048])
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode") is True
    assert printer.last_size_verified is True
    assert printer.last_upload_replaced is False
    # Nothing is deleted up front; the bytes go to a temporary name and are
    # renamed onto the final name once the size matches.
    assert ftp.deleted == []
    assert len(ftp.stor_calls) == 1
    temp = ftp.stor_calls[0]["remote_path"]
    assert temp.startswith("/model/" + UPLOAD_TEMP_PREFIX)
    assert ftp.renamed == [(temp, "/model/job.gcode")]
    assert ftp.stor_calls[0]["rest"] is None


def test_size_mismatch_then_retry_succeeds(monkeypatch, local_file, sleeps):
    calls, sleep = sleeps
    path = local_file(2048)
    # First attempt "succeeds" (no exception) but verify shows a mismatch;
    # second attempt verifies correctly.
    ftp = FakeFTP(size_script=[1024, 2048])
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", sleep=sleep) is True
    assert len(ftp.stor_calls) == 2
    # Mismatch (1024 < 2048) resumes from the reported offset.
    assert ftp.stor_calls[1]["rest"] == 1024
    assert calls  # backoff sleep was invoked


def test_size_raises_after_success_accepts_with_warning(monkeypatch, local_file, caplog):
    path = local_file(2048)
    ftp = FakeFTP(size_script=[ftplib.error_perm("550 SIZE not supported")])
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    with caplog.at_level("WARNING", logger="bambu.printer"):
        result = printer.upload_file(path, "/model/job.gcode")
    assert result is True
    assert printer.last_size_verified is False
    assert any("Could not verify remote size" in r.message for r in caplog.records)


def test_mid_transfer_failure_resumes_from_probed_offset(monkeypatch, local_file, sleeps):
    calls, sleep = sleeps
    path = local_file(2048)
    ftp_fail = FakeFTP(size_script=[1024], storbinary_script=[OSError("connection reset")])
    ftp_probe = ftp_fail  # probe reuses same connection type/instance in this scenario
    ftp_ok = FakeFTP(size_script=[2048])
    factory = FakeFTPFactory([ftp_fail, ftp_probe, ftp_ok])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", sleep=sleep) is True
    assert ftp_ok.stor_calls[0]["rest"] == 1024
    assert ftp_ok.stor_calls[0]["offset"] == 1024
    assert calls


def test_stale_same_size_file_without_transfer_is_not_shortcut(monkeypatch, local_file, sleeps):
    """A same-size remote file must not be trusted unless a STOR was attempted
    this run. Here the very first connection fails before any STOR call, so
    the probe seeing remote==local must trigger a restart, not success."""
    calls, sleep = sleeps
    path = local_file(2048)

    class DeadOnEnterFTP(FakeFTP):
        pass

    # get_ftp_client's __enter__ succeeds (FakeFTP itself), but we simulate a
    # failure occurring inside the `with` block before storbinary executes by
    # raising directly from storbinary on the very first attempt, without any
    # bytes ever having been sent — attempted_transfer is still True in that
    # case in the real implementation (set right before the call), so to test
    # the true "no transfer attempted yet" path we fail on `open`/delete phase
    # instead: simulate by making the *first* FTP's delete raise, and the
    # probe (second connection) show a stale same-size file, while storbinary
    # never even ran because get_ftp_client's __enter__ itself blew up.
    class BrokenConnectFactory:
        def __init__(self, probe_ftp, real_ftp):
            self.calls = 0
            self.probe_ftp = probe_ftp
            self.real_ftp = real_ftp

        def __call__(self, printer, timeout=60):
            self.calls += 1
            if self.calls == 1:
                raise OSError("connection refused")
            if self.calls == 2:
                return self.probe_ftp
            return self.real_ftp

    probe_ftp = FakeFTP(size_script=[2048])  # stale file already at full size
    real_ftp = FakeFTP(size_script=[2048])
    factory = BrokenConnectFactory(probe_ftp, real_ftp)
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", sleep=sleep) is True
    # The stale file must have been deleted (restart from zero), and the real
    # transfer must upload from the beginning, not shortcut via probe.
    assert len(probe_ftp.deleted) == 1
    assert UPLOAD_TEMP_PREFIX in probe_ftp.deleted[0]
    assert real_ftp.stor_calls[0]["rest"] is None
    assert real_ftp.stor_calls[0]["offset"] == 0


def test_stale_same_size_after_real_transfer_attempt_is_trusted(monkeypatch, local_file, sleeps):
    """Once a STOR was actually attempted this run, a same-size probe result
    on retry is trusted as verified success (no need to re-transfer)."""
    calls, sleep = sleeps
    path = local_file(2048)
    ftp_fail = FakeFTP(size_script=[2048], storbinary_script=[OSError("reset")])
    factory = FakeFTPFactory([ftp_fail, ftp_fail])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", sleep=sleep) is True
    # Only one STOR attempt happened; the probe's size match ended the retry loop.
    assert len(ftp_fail.stor_calls) == 1


def test_remote_larger_than_local_restarts_from_zero(monkeypatch, local_file, sleeps):
    calls, sleep = sleeps
    path = local_file(1024)
    ftp_fail = FakeFTP(size_script=[4096], storbinary_script=[OSError("reset")])
    ftp_ok = FakeFTP(size_script=[1024])
    factory = FakeFTPFactory([ftp_fail, ftp_fail, ftp_ok])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", sleep=sleep) is True
    assert [d for d in ftp_fail.deleted if UPLOAD_TEMP_PREFIX in d]
    assert "/model/job.gcode" not in ftp_fail.deleted
    assert ftp_ok.stor_calls[0]["rest"] is None
    assert ftp_ok.stor_calls[0]["offset"] == 0


def test_auth_error_530_fails_immediately_with_access_code_message(monkeypatch, local_file, caplog):
    from bambu_cli.errors import AuthError

    path = local_file(1024)
    ftp = FakeFTP(storbinary_script=[ftplib.error_perm("530 Login incorrect")])
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    with caplog.at_level("ERROR", logger="bambu.printer"), pytest.raises(AuthError) as exc_info:
        printer.upload_file(path, "/model/job.gcode")
    assert "access code" in str(exc_info.value).lower()
    assert ftp.stor_calls  # only one attempt made
    assert len(ftp.stor_calls) == 1
    assert any("access code" in r.message for r in caplog.records)


def test_other_permanent_error_550_fails_immediately(monkeypatch, local_file):
    from bambu_cli.errors import UploadError

    path = local_file(1024)
    ftp = FakeFTP(storbinary_script=[ftplib.error_perm("550 Permission denied")] * 2)
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    with pytest.raises(UploadError, match="550 Permission denied"):
        printer.upload_file(path, "/model/job.gcode")
    # The temporary-name upload is refused, so the final name is tried once;
    # that refusal is final.
    assert len(ftp.stor_calls) == 2
    assert UPLOAD_TEMP_PREFIX in ftp.stor_calls[0]["remote_path"]
    assert ftp.stor_calls[1]["remote_path"] == "/model/job.gcode"


def test_retries_exhausted_returns_false(monkeypatch, local_file, sleeps):
    calls, sleep = sleeps
    path = local_file(1024)
    ftp = FakeFTP(
        size_script=[OSError("no size")] * 10,
        storbinary_script=[OSError("fail")] * 10,
    )
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", sleep=sleep) is False
    # 1 initial attempt + 3 retries = 4 storbinary calls total
    assert len(ftp.stor_calls) == 4
    assert len(calls) == 3


def test_backoff_delays_increase_and_no_real_sleep(monkeypatch, local_file):
    path = local_file(1024)
    ftp = FakeFTP(
        size_script=[OSError("no size")] * 10,
        storbinary_script=[OSError("fail")] * 10,
    )
    factory = FakeFTPFactory([ftp])
    _patch_ftp(monkeypatch, factory)

    recorded = []
    printer = make_printer()
    # Remove jitter for a deterministic increasing-delay assertion.
    monkeypatch.setattr("random.uniform", lambda a, b: 0)
    assert printer.upload_file(path, "/model/job.gcode", sleep=recorded.append) is False
    assert recorded == sorted(recorded)
    assert len(recorded) == 3
    assert recorded[0] < recorded[1] < recorded[2]


def test_remote_path_injection_rejected(monkeypatch, local_file, tmp_path):
    path = local_file(1024)
    printer = make_printer()

    # upload_file
    assert printer.upload_file(path, "/model/test.gcode\r\nDELE /model/bad.gcode") is False
    assert printer.upload_file(path, "/model/test\0.gcode") is False
    assert printer.upload_file(path, "/model/test\n.gcode") is False

    # download_file
    target = str(tmp_path / "out.gcode")
    assert printer.download_file("/model/test.gcode\r\nDELE /model/bad.gcode", target) is False
    assert printer.download_file("/model/test\0.gcode", target) is False

    # delete_file
    assert printer.delete_file("/model/test.gcode\r\nDELE /model/bad.gcode") is False
    assert printer.delete_file("/model/test\0.gcode") is False

    # list_files
    assert printer.list_files("/model/\r\n") is None
    assert printer.list_files("/model/\0") is None


@pytest.mark.parametrize(
    "rest_err",
    [
        "502 REST not implemented",
        "504 Command not implemented for that parameter",
    ],
)
def test_rest_5xx_fallback_deletes_partial_calls_on_resume_0_and_uploads_from_zero(
    monkeypatch, local_file, sleeps, rest_err
):
    calls, sleep = sleeps
    path = local_file(2048)
    resume_offsets = []

    ftp_fail = FakeFTP(size_script=[1024], storbinary_script=[OSError("connection reset")])
    ftp_probe = ftp_fail
    ftp_retry = FakeFTP(
        size_script=[2048],
        storbinary_script=[ftplib.error_perm(rest_err), None],
    )
    factory = FakeFTPFactory([ftp_fail, ftp_probe, ftp_retry])
    _patch_ftp(monkeypatch, factory)

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", on_resume=resume_offsets.append, sleep=sleep) is True
    assert printer.last_size_verified is True
    assert resume_offsets == [1024, 0]
    temp = ftp_retry.stor_calls[0]["remote_path"]
    assert UPLOAD_TEMP_PREFIX in temp
    assert ftp_retry.deleted == [temp]
    assert len(ftp_retry.stor_calls) == 2
    assert ftp_retry.stor_calls[0] == {"remote_path": temp, "rest": 1024, "offset": 1024}
    assert ftp_retry.stor_calls[1] == {"remote_path": temp, "rest": None, "offset": 0}
    assert calls


def test_rest_fallback_suppresses_delete_error_and_does_not_loop_when_rest_none_fails(monkeypatch, local_file, sleeps):
    from bambu_cli.errors import UploadError

    _, sleep = sleeps
    path = local_file(2048)
    resume_offsets = []

    class DeleteErrorFTP(FakeFTP):
        def delete(self, path):
            self.deleted.append(path)
            raise OSError("delete socket glitch")

    ftp_fail = FakeFTP(size_script=[1024], storbinary_script=[OSError("connection reset")])
    ftp_retry = DeleteErrorFTP(
        size_script=[2048],
        storbinary_script=[ftplib.error_perm("502 REST not implemented"), None],
    )
    _patch_ftp(monkeypatch, FakeFTPFactory([ftp_fail, ftp_fail, ftp_retry]))

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", on_resume=resume_offsets.append, sleep=sleep) is True
    assert resume_offsets == [1024, 0]
    temp = ftp_retry.stor_calls[0]["remote_path"]
    assert ftp_retry.deleted == [temp]
    assert ftp_retry.stor_calls[1] == {"remote_path": temp, "rest": None, "offset": 0}

    # When rest=None itself fails with 502 error_perm, must raise UploadError without looping.
    ftp_perm_on_zero = FakeFTP(
        storbinary_script=[ftplib.error_perm("502 Command not implemented")] * 3,
    )
    printer = make_printer()
    _patch_ftp(monkeypatch, FakeFTPFactory([ftp_perm_on_zero]))
    with pytest.raises(UploadError, match="502 Command not implemented"):
        printer.upload_file(path, "/model/job.gcode", sleep=sleep)
    # Temporary name, then the final name: two tries, no loop.
    assert len(ftp_perm_on_zero.stor_calls) == 2

    # Also if the fallback upload (rest=None) after a 502 REST failure fails with 502, must not loop.
    ftp_fail2 = FakeFTP(size_script=[1024], storbinary_script=[OSError("connection reset")])
    ftp_perm_fallback = FakeFTP(
        storbinary_script=[
            ftplib.error_perm("502 REST not implemented"),
            ftplib.error_perm("502 STOR not implemented"),
            ftplib.error_perm("502 STOR not implemented"),
        ],
    )
    printer = make_printer()
    _patch_ftp(monkeypatch, FakeFTPFactory([ftp_fail2, ftp_fail2, ftp_perm_fallback]))
    with pytest.raises(UploadError, match="502 STOR not implemented"):
        printer.upload_file(path, "/model/job.gcode", sleep=sleep)
    assert len(ftp_perm_fallback.stor_calls) == 3


def test_non_rest_perm_error_during_resume_raises_immediately_without_fallback(monkeypatch, local_file, sleeps):
    from bambu_cli.errors import AuthError, UploadError

    _, sleep = sleeps
    path = local_file(2048)

    for err_msg, exc_cls in (
        ("550 Permission denied", UploadError),
        ("550 Access restricted", UploadError),
        ("530 Login incorrect", AuthError),
    ):
        resume_offsets = []
        ftp_fail = FakeFTP(size_script=[1024], storbinary_script=[OSError("connection reset")])
        ftp_retry = FakeFTP(storbinary_script=[ftplib.error_perm(err_msg), None])
        _patch_ftp(monkeypatch, FakeFTPFactory([ftp_fail, ftp_fail, ftp_retry]))

        printer = make_printer()
        with pytest.raises(exc_cls):
            printer.upload_file(path, "/model/job.gcode", on_resume=resume_offsets.append, sleep=sleep)
        assert resume_offsets == [1024]
        # No direct-upload fallback after bytes were already sent; the
        # temporary file is removed on the way out.
        assert len(ftp_retry.stor_calls) == 1
        assert [UPLOAD_TEMP_PREFIX in d for d in ftp_retry.deleted] == ([] if exc_cls is AuthError else [True])


def test_oversized_remote_on_attempt_1_calls_on_resume_0_on_retry(monkeypatch, local_file, sleeps):
    calls, sleep = sleeps
    filesize = 1024
    path = local_file(filesize)
    resume_offsets = []

    ftp = FakeFTP(size_script=[filesize + 1, filesize])
    _patch_ftp(monkeypatch, FakeFTPFactory([ftp]))

    printer = make_printer()
    assert printer.upload_file(path, "/model/job.gcode", on_resume=resume_offsets.append, sleep=sleep) is True
    assert printer.last_size_verified is True
    assert resume_offsets == [0]
    assert len(ftp.stor_calls) == 2
    assert ftp.stor_calls[1]["rest"] is None
    assert ftp.stor_calls[1]["offset"] == 0
    assert any(UPLOAD_TEMP_PREFIX in d for d in ftp.deleted)
    assert "/model/job.gcode" not in ftp.deleted
    assert calls
