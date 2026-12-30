"""Unit tests for FTPS download_file BaseException/KeyboardInterrupt cleanup."""

import ftplib
import os
import ssl
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

from bambu_cli.errors import ConfigError, TLSError
from bambu_cli.protocols import ftps
from tests.bambu_test_base import _test_printer


class TestDownloadFileInterruptCleanup(unittest.TestCase):
    """download_file must close its temp fd and unlink the .part file on BaseException."""

    def _track_mkstemp(self):
        created: list[tuple[int, str]] = []
        real_mkstemp = tempfile.mkstemp

        def _spy_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            created.append((fd, path))
            return fd, path

        return created, _spy_mkstemp

    def test_keyboard_interrupt_in_get_ftp_client_closes_fd_and_unlinks_part(self):
        created, spy_mkstemp = self._track_mkstemp()
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "out.gcode")
            printer = _test_printer()
            printer.get_ftp_client = MagicMock(side_effect=KeyboardInterrupt("aborted"))

            with patch("tempfile.mkstemp", side_effect=spy_mkstemp), self.assertRaises(KeyboardInterrupt):
                printer.download_file("/model/out.gcode", local)

            self.assertEqual(len(created), 1)
            fd, partial_path = created[0]
            with self.assertRaises(OSError):
                os.fstat(fd)
            self.assertFalse(os.path.exists(partial_path))
            self.assertFalse(os.path.exists(local))
            self.assertEqual([p for p in os.listdir(d) if p.endswith(".part")], [])

    def test_keyboard_interrupt_in_retrbinary_closes_fd_and_unlinks_part(self):
        created, spy_mkstemp = self._track_mkstemp()
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "out.gcode")
            with open(local, "wb") as f:
                f.write(b"existing")

            mock_ftp = MagicMock()

            def _interrupt_retr(_cmd, cb, blocksize=None):
                cb(b"partial-bytes")
                raise KeyboardInterrupt("aborted mid-transfer")

            mock_ftp.retrbinary.side_effect = _interrupt_retr
            mock_get_ftp = MagicMock()
            mock_get_ftp.return_value.__enter__.return_value = mock_ftp

            printer = _test_printer()
            printer.get_ftp_client = mock_get_ftp

            with patch("tempfile.mkstemp", side_effect=spy_mkstemp), self.assertRaises(KeyboardInterrupt):
                printer.download_file("/model/out.gcode", local)

            self.assertEqual(len(created), 1)
            fd, partial_path = created[0]
            with self.assertRaises(OSError):
                os.fstat(fd)
            self.assertFalse(os.path.exists(partial_path))
            with open(local, "rb") as f:
                self.assertEqual(f.read(), b"existing")
            self.assertEqual([p for p in os.listdir(d) if p.endswith(".part")], [])


class TestImplicitFTPSHardening(unittest.TestCase):
    def test_connect_forwards_source_address_only_when_set(self):
        seen_calls: list[tuple[tuple, dict]] = []

        def fake_connect(*args, **kwargs):
            seen_calls.append((args, kwargs))
            sock = MagicMock()
            sock.family = 2
            return sock

        tls = MagicMock()
        tls.getpeercert.return_value = b"\x30\x82der"
        tls.makefile.return_value = MagicMock()
        ctx = MagicMock()
        ctx.wrap_socket.return_value = tls

        ftp = ftps.ImplicitFTPS()
        ftp.printer = types.SimpleNamespace(cert_fingerprint=None, insecure_tls=True)
        ftp.getresp = MagicMock(return_value="220 OK")
        ftp.connect(
            "192.0.2.1",
            990,
            5,
            source_address=("127.0.0.1", 0),
            create_connection=fake_connect,
            ssl_context_cls=lambda _proto: ctx,
        )
        self.assertEqual(seen_calls[-1], ((("192.0.2.1", 990), 5), {"source_address": ("127.0.0.1", 0)}))

        ftp_no_src = ftps.ImplicitFTPS()
        ftp_no_src.printer = types.SimpleNamespace(cert_fingerprint=None, insecure_tls=True)
        ftp_no_src.getresp = MagicMock(return_value="220 OK")
        ftp_no_src.connect(
            "192.0.2.1",
            990,
            5,
            source_address=None,
            create_connection=fake_connect,
            ssl_context_cls=lambda _proto: ctx,
        )
        self.assertEqual(seen_calls[-1], ((("192.0.2.1", 990), 5), {}))

    def test_ntransfercmd_closes_data_socket_on_config_error(self):
        client = ftps.ImplicitFTPS.__new__(ftps.ImplicitFTPS)
        client._prot_p = True
        client.host = "192.0.2.1"
        client.printer = types.SimpleNamespace(cert_fingerprint=12345, insecure_tls=False)
        client.sock = MagicMock(spec=ssl.SSLSocket)
        client.sock.session = None

        raw_conn = MagicMock()
        wrapped_conn = MagicMock()
        wrapped_conn.getpeercert.return_value = b"\x30\x82der"
        client.sock.context.wrap_socket.return_value = wrapped_conn

        with (
            patch.object(ftplib.FTP, "ntransfercmd", return_value=(raw_conn, 10)),
            self.assertRaises(ConfigError),
        ):
            client.ntransfercmd("STOR /model/test.3mf")

        wrapped_conn.close.assert_called_once_with()


class TestPrinterFtpOperations(unittest.TestCase):
    def test_get_ftp_client_defaults_timeout_and_suppresses_close_error(self):
        printer = _test_printer()
        printer.ftps_timeout = 22.5
        fake_client = MagicMock()
        fake_client.close.side_effect = ssl.SSLError("close error")

        with (
            patch("bambu_cli.protocols.ftps._create_raw_ftp", return_value=fake_client) as create_ftp,
            printer.get_ftp_client() as client,
        ):
            self.assertIs(client, fake_client)

        create_ftp.assert_called_once_with(printer, timeout=22.5)
        fake_client.close.assert_called_once_with()

    def test_download_file_invokes_progress_callback_with_byte_counts(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "out.gcode")
            mock_ftp = MagicMock()

            def _retr(_cmd, cb, blocksize=None):
                cb(b"hello")
                cb(b" world!")

            mock_ftp.retrbinary.side_effect = _retr
            mock_ftp.size.return_value = 12
            cm = MagicMock()
            cm.__enter__.return_value = mock_ftp
            cm.__exit__.return_value = False

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(return_value=cm)

            counts: list[int] = []
            ok = printer.download_file("/model/out.gcode", local, progress_callback=counts.append)

            self.assertTrue(ok)
            self.assertEqual(counts, [5, 7])
            self.assertTrue(printer.last_size_verified)
            with open(local, "rb") as f:
                self.assertEqual(f.read(), b"hello world!")

    def test_download_file_size_502_sets_last_size_verified_false(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "out.gcode")
            mock_ftp = MagicMock()

            def _retr(_cmd, cb, blocksize=None):
                cb(b"payload")

            mock_ftp.retrbinary.side_effect = _retr
            mock_ftp.size.side_effect = ftplib.error_perm("502 SIZE not implemented")
            cm = MagicMock()
            cm.__enter__.return_value = mock_ftp
            cm.__exit__.return_value = False

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(return_value=cm)

            ok = printer.download_file("/model/out.gcode", local)

            self.assertTrue(ok)
            self.assertIs(printer.last_size_verified, False)
            with open(local, "rb") as f:
                self.assertEqual(f.read(), b"payload")

    def test_upload_file_clears_last_upload_error_after_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "job.gcode")
            with open(local, "wb") as f:
                f.write(b"a" * 1024)

            ftp_fail = MagicMock()
            ftp_fail.storbinary.side_effect = OSError("transient reset")
            ftp_probe = MagicMock()
            ftp_probe.size.return_value = 512
            ftp_ok = MagicMock()
            ftp_ok.size.return_value = 1024

            cms = []
            for ftp in (ftp_fail, ftp_probe, ftp_ok):
                cm = MagicMock()
                cm.__enter__.return_value = ftp
                cm.__exit__.return_value = False
                cms.append(cm)

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(side_effect=cms)
            ok = printer.upload_file(local, "/model/job.gcode", sleep=lambda _s: None)

            self.assertTrue(ok)
            self.assertIsNone(printer.last_upload_error)
            self.assertTrue(printer.last_size_verified)

    def test_upload_file_clears_last_upload_error_on_recovery_probe_shortcut(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "job.gcode")
            with open(local, "wb") as f:
                f.write(b"a" * 1024)

            ftp_fail = MagicMock()
            ftp_fail.storbinary.side_effect = ssl.SSLError("EOF without close-notify")
            ftp_probe = MagicMock()
            ftp_probe.size.return_value = 1024
            # Every byte is in the temporary file; the next connection renames it.
            ftp_final = MagicMock()
            ftp_final.size.return_value = 1024

            cms = []
            for ftp in (ftp_fail, ftp_probe, ftp_final):
                cm = MagicMock()
                cm.__enter__.return_value = ftp
                cm.__exit__.return_value = False
                cms.append(cm)

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(side_effect=cms)
            ok = printer.upload_file(local, "/model/job.gcode", sleep=lambda _s: None)

            self.assertTrue(ok)
            self.assertIsNone(printer.last_upload_error)
            self.assertTrue(printer.last_size_verified)
            temp = ftp_fail.storbinary.call_args.args[0].split(" ", 1)[1]
            ftp_final.rename.assert_called_once_with(temp, "/model/job.gcode")
            ftp_final.storbinary.assert_not_called()

    def test_upload_file_all_four_attempts_size_mismatch_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "job.gcode")
            with open(local, "wb") as f:
                f.write(b"a" * 2048)

            mock_ftp = MagicMock()
            mock_ftp.size.return_value = 1024
            cm = MagicMock()
            cm.__enter__.return_value = mock_ftp
            cm.__exit__.return_value = False

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(return_value=cm)
            ok = printer.upload_file(local, "/model/job.gcode", sleep=lambda _s: None)

            self.assertFalse(ok)
            self.assertEqual(printer.last_upload_attempts, 4)
            self.assertEqual(printer.last_upload_error, "size mismatch (remote 1024, expected 2048)")
            self.assertEqual(mock_ftp.storbinary.call_count, 4)

    def test_upload_file_rest_unsupported_fallback_failure_resets_to_zero(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "job.gcode")
            with open(local, "wb") as f:
                f.write(b"a" * 2048)

            ftp_0 = MagicMock()
            ftp_0.storbinary.side_effect = OSError("drop 0")
            ftp_probe_0 = MagicMock()
            ftp_probe_0.size.return_value = 1024

            ftp_1 = MagicMock()
            ftp_1.storbinary.side_effect = [
                ftplib.error_perm("502 REST not implemented"),
                OSError("fallback drop 1"),
            ]
            ftp_probe_1 = MagicMock()
            ftp_probe_1.size.return_value = 256

            ftp_2 = MagicMock()
            ftp_2.size.return_value = 2048

            cms = []
            for ftp in (ftp_0, ftp_probe_0, ftp_1, ftp_probe_1, ftp_2):
                cm = MagicMock()
                cm.__enter__.return_value = ftp
                cm.__exit__.return_value = False
                cms.append(cm)

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(side_effect=cms)
            ok = printer.upload_file(local, "/model/job.gcode", sleep=lambda _s: None)

            self.assertTrue(ok)
            temp = ftp_2.storbinary.call_args.args[0].split(" ", 1)[1]
            self.assertIn("plate-upload-", temp)
            ftp_probe_1.delete.assert_called_once_with(temp)
            ftp_2.rename.assert_called_once_with(temp, "/model/job.gcode")
            self.assertIsNone(ftp_2.storbinary.call_args.kwargs["rest"])
            self.assertIsNone(printer.last_upload_error)

    def test_download_file_tls_error_from_bambu_error_cleans_up_part(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "out.gcode")
            printer = _test_printer()
            printer.get_ftp_client = MagicMock(
                side_effect=TLSError("FTPS pin mismatch", transport="ftps", reason="pin_mismatch")
            )
            with self.assertRaises(TLSError):
                printer.download_file("/model/out.gcode", local)
            self.assertEqual([p for p in os.listdir(d) if p.endswith(".part")], [])

    def test_upload_file_caps_recovery_probe_timeout_at_ftps_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "job.gcode")
            with open(local, "wb") as f:
                f.write(b"a" * 1024)

            for caller_timeout, expected_probe_timeout in ((180.0, 30.0), (5.0, 5.0)):
                ftp_fail = MagicMock()
                ftp_fail.storbinary.side_effect = OSError("transient reset")
                ftp_probe = MagicMock()
                ftp_probe.size.return_value = 512
                ftp_ok = MagicMock()
                ftp_ok.size.return_value = 1024

                cms = []
                for ftp in (ftp_fail, ftp_probe, ftp_ok):
                    cm = MagicMock()
                    cm.__enter__.return_value = ftp
                    cm.__exit__.return_value = False
                    cms.append(cm)

                printer = _test_printer()
                printer.ftps_timeout = 30.0
                printer.get_ftp_client = MagicMock(side_effect=cms)
                ok = printer.upload_file(local, "/model/job.gcode", timeout=caller_timeout, sleep=lambda _s: None)

                self.assertTrue(ok)
                timeouts = [call.kwargs["timeout"] for call in printer.get_ftp_client.call_args_list]
                self.assertEqual(timeouts, [caller_timeout, expected_probe_timeout, caller_timeout])


if __name__ == "__main__":
    unittest.main()
