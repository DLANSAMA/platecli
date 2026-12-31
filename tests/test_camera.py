import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from bambu_cli.commands.snapshot import _require_localhost_streamer_url, _write_snapshot_atomic


class TestCameraBase(unittest.TestCase):
    def test_require_localhost_streamer_url_valid(self):
        args = MagicMock()
        _require_localhost_streamer_url(args, "http://localhost:8080/stream", "out.jpg")
        _require_localhost_streamer_url(args, "http://127.0.0.1:8080/stream", "out.jpg")
        _require_localhost_streamer_url(args, "https://localhost:8080/stream", "out.jpg")
        _require_localhost_streamer_url(args, "http://[::1]:8080/stream", "out.jpg")
        # Should not raise any error

    @patch("bambu_cli.commands.snapshot.abort")
    def test_require_localhost_streamer_url_invalid(self, mock_abort):
        mock_abort.side_effect = SystemExit(3)
        args = MagicMock()

        # Test non-localhost
        with self.assertRaises(SystemExit):
            _require_localhost_streamer_url(args, "http://remote-server:8080/stream", "out.jpg")

        # Test invalid scheme
        with self.assertRaises(SystemExit):
            _require_localhost_streamer_url(args, "ftp://localhost:8080/stream", "out.jpg")

    def test_write_snapshot_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            outpath = os.path.join(td, "snapshot.jpg")
            data = b"fake-image-data"
            _write_snapshot_atomic(outpath, data)
            self.assertTrue(os.path.exists(outpath))
            with open(outpath, "rb") as f:
                self.assertEqual(f.read(), data)

    @patch("os.replace")
    def test_write_snapshot_atomic_failure(self, mock_replace):
        # Trigger an exception during os.replace to test cleanup
        mock_replace.side_effect = PermissionError("Permission denied")
        with tempfile.TemporaryDirectory() as td:
            outpath = os.path.join(td, "snapshot.jpg")
            data = b"fake-image-data"

            with self.assertRaises(PermissionError):
                _write_snapshot_atomic(outpath, data)

            # The temp file should have been unlinked
            # Let's verify by checking if there's any file in the temp directory
            # (since we passed the dir as output's directory)
            self.assertEqual(os.listdir(td), [])

    def test_grab_camera_frame_direct_simulation_short_circuits(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        printer = MagicMock(simulation_mode=True, ip="10.0.0.1", access_code="12345678")
        connect = MagicMock(side_effect=AssertionError("must not connect in sim mode"))
        ssl_factory = MagicMock(side_effect=AssertionError("must not build SSL context in sim mode"))

        result = _grab_camera_frame_direct(
            printer,
            timeout=5,
            create_connection=connect,
            ssl_context_factory=ssl_factory,
        )
        self.assertIsNone(result)
        connect.assert_not_called()
        ssl_factory.assert_not_called()

    def test_grab_camera_frame_direct_overall_deadline_stops_slow_trickle(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        printer = MagicMock(
            simulation_mode=False,
            ip="10.0.0.1",
            access_code="12345678",
            cert_fingerprint=None,
            insecure_tls=True,
        )
        tls_sock = MagicMock()
        # Slow trickle: 1 byte per recv forever
        tls_sock.recv.return_value = b"\x00"
        ssl_ctx = MagicMock()
        ssl_ctx.wrap_socket.return_value = tls_sock
        ticks = iter([100.0, 100.5, 100.75, 101.0, 102.5, 103.0])

        with (
            patch("bambu_cli.protocols.camera.time.monotonic", side_effect=lambda: next(ticks, 200.0)),
            self.assertRaises(TimeoutError),
        ):
            _grab_camera_frame_direct(
                printer,
                timeout=2.0,
                create_connection=MagicMock(return_value=MagicMock()),
                ssl_context_factory=lambda: ssl_ctx,
            )
        tls_sock.close.assert_called_once()

    def test_grab_camera_frame_direct_preserves_last_frame_on_deadline(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        printer = MagicMock(
            simulation_mode=False,
            ip="10.0.0.1",
            access_code="12345678",
            cert_fingerprint=None,
            insecure_tls=True,
        )
        valid_jpeg = b"\xff\xd8\xff\xd9"
        tls_sock = MagicMock()
        tls_sock.recv.side_effect = [
            len(valid_jpeg).to_bytes(4, "little") + b"\x00" * 12,
            valid_jpeg,
            b"\x00",
        ]
        ssl_ctx = MagicMock()
        ssl_ctx.wrap_socket.return_value = tls_sock
        # Deadline is 102.0; frame 1 completes cleanly, then frame 2 times out.
        ticks = iter([100.0, 100.1, 100.15, 100.2, 100.3, 100.4, 102.5])

        with patch("bambu_cli.protocols.camera.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
            result = _grab_camera_frame_direct(
                printer,
                timeout=2.0,
                skip_frames=5,
                create_connection=MagicMock(return_value=MagicMock()),
                ssl_context_factory=lambda: ssl_ctx,
            )
        self.assertEqual(result, valid_jpeg)
        tls_sock.close.assert_called_once()

    def test_grab_camera_frame_direct_sets_remaining_timeout_before_wrap_socket(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        printer = MagicMock(
            simulation_mode=False,
            ip="10.0.0.1",
            access_code="12345678",
            cert_fingerprint=None,
            insecure_tls=True,
        )
        valid_jpeg = b"\xff\xd8\xff\xd9"
        events = []
        raw_sock = MagicMock()
        raw_sock.settimeout.side_effect = lambda t: events.append(("sock.settimeout", t))
        tls_sock = MagicMock()
        tls_sock.recv.side_effect = [
            len(valid_jpeg).to_bytes(4, "little") + b"\x00" * 12,
            valid_jpeg,
        ]
        ssl_ctx = MagicMock()
        ssl_ctx.wrap_socket.side_effect = lambda s, **kw: events.append(("wrap_socket", s)) or tls_sock
        # Start at 100.0 (deadline 105.0); before wrap_socket time is 101.25 -> 3.75s left.
        ticks = iter([100.0, 101.25, 101.5, 101.6, 101.7, 101.8])

        with patch("bambu_cli.protocols.camera.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
            result = _grab_camera_frame_direct(
                printer,
                timeout=5.0,
                create_connection=MagicMock(return_value=raw_sock),
                ssl_context_factory=lambda: ssl_ctx,
            )

        self.assertEqual(result, valid_jpeg)
        self.assertEqual(events[:2], [("sock.settimeout", 3.75), ("wrap_socket", raw_sock)])
        tls_sock.close.assert_called_once()

    def test_grab_camera_frame_direct_preresolves_ip_and_keeps_server_hostname(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        printer = MagicMock(
            simulation_mode=False,
            ip="printer.local",
            access_code="12345678",
            cert_fingerprint=None,
            insecure_tls=True,
        )
        valid_jpeg = b"\xff\xd8\xff\xd9"
        tls_sock = MagicMock()
        tls_sock.recv.side_effect = [
            len(valid_jpeg).to_bytes(4, "little") + b"\x00" * 12,
            valid_jpeg,
        ]
        ssl_ctx = MagicMock()
        ssl_ctx.wrap_socket.return_value = tls_sock
        create_connection = MagicMock(return_value=MagicMock())

        with patch("bambu_cli.protocols.camera._resolve_ip", return_value="10.0.0.42") as resolve_mock:
            result = _grab_camera_frame_direct(
                printer,
                timeout=7,
                create_connection=create_connection,
                ssl_context_factory=lambda: ssl_ctx,
            )

        self.assertEqual(result, valid_jpeg)
        resolve_mock.assert_called_once_with("printer.local", timeout=7.0)
        create_connection.assert_called_once_with(("10.0.0.42", 6000), timeout=7)
        self.assertEqual(ssl_ctx.wrap_socket.call_args.kwargs["server_hostname"], "printer.local")
        tls_sock.close.assert_called_once()

    def test_grab_camera_frame_direct_timeout_none_and_tls_without_settimeout(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        printer = MagicMock(
            simulation_mode=False,
            ip="10.0.0.1",
            access_code="12345678",
            cert_fingerprint=None,
            insecure_tls=True,
        )
        valid_jpeg = b"\xff\xd8\xff\xd9"

        class _TlsNoSettimeout:
            def __init__(self):
                self._chunks = iter(
                    [
                        len(valid_jpeg).to_bytes(4, "little") + b"\x00" * 12,
                        valid_jpeg,
                    ]
                )
                self.closed = False

            def sendall(self, data):
                pass

            def recv(self, n):
                return next(self._chunks)

            def close(self):
                self.closed = True

        tls_sock = _TlsNoSettimeout()
        ssl_ctx = MagicMock()
        ssl_ctx.wrap_socket.return_value = tls_sock
        create_connection = MagicMock(return_value=MagicMock())

        result = _grab_camera_frame_direct(
            printer,
            timeout=None,
            create_connection=create_connection,
            ssl_context_factory=lambda: ssl_ctx,
        )
        self.assertEqual(result, valid_jpeg)
        self.assertTrue(tls_sock.closed)
        conn_timeout = create_connection.call_args.kwargs["timeout"]
        self.assertIsInstance(conn_timeout, float)
        self.assertGreater(conn_timeout, 0.0)
        self.assertLessEqual(conn_timeout, 12.0)

    def test_grab_camera_frame_direct_rejects_non_ascii_or_long_access_code(self):
        from bambu_cli.protocols.camera import _grab_camera_frame_direct

        connect = MagicMock(side_effect=AssertionError("must not connect"))
        for bad_code in ("pässword", "a" * 33):
            printer = MagicMock(
                simulation_mode=False,
                ip="10.0.0.1",
                access_code=bad_code,
                cert_fingerprint=None,
                insecure_tls=True,
            )
            with self.assertRaises(ValueError):
                _grab_camera_frame_direct(printer, create_connection=connect)
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
