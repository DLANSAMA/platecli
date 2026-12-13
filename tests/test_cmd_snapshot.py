"""The snapshot command itself: direct grab, Docker streamer fallback, and error paths."""

import hashlib

from tests.bambu_test_base import *  # noqa: F401,F403
from bambu_cli.errors import BambuError


class TestBambuCmdSnapshot(unittest.TestCase):
    def _logger_patch(self):
        return patch("bambu_cli.logging_utils.logger", new=MagicMock())

    def test_cmd_snapshot_non_localhost_url_blocked_before_any_request(self):
        """A non-localhost camera_stream_url must be rejected before the
        readiness-polling loop issues any request (validate-then-use)."""
        from bambu_cli.commands import cmd_snapshot

        mock_run = MagicMock()
        mock_urlopen = MagicMock()
        mock_logger = MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"
        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(
                camera_stream_url="http://evil.example.com:8080/frame.jpeg",
                camera_allow_streamer=True,
            ),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )
        self.assertEqual(
            getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 1
        )  # EXIT_CONFIG_ERROR
        mock_urlopen.assert_not_called()
        mock_run.assert_not_called()
        self.assertTrue(any("must point to localhost" in c[0][0] for c in mock_logger.error.call_args_list))

    def test_cmd_snapshot_invalid_output_path(self):
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        args = MagicMock()
        args.output = "-invalid.jpg"
        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            patch("sys.exit", side_effect=SystemExit(3)),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(args)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        mock_logger.error.assert_called_with("Invalid output path: -invalid.jpg")

    def test_cmd_snapshot_url_error(self):
        from bambu_cli.commands import cmd_snapshot
        import urllib.error

        mock_logger = MagicMock()
        mock_run = MagicMock()
        mock_run_result = MagicMock()
        mock_run_result.returncode = 0
        mock_run_result.stdout = "true"
        mock_run.return_value = mock_run_result

        mock_urlopen = MagicMock(side_effect=urllib.error.URLError("Network Error"))
        args = MagicMock()
        args.output = "snap.jpg"

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(camera_allow_streamer=True),
            patch("sys.exit", side_effect=SystemExit(2)),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_logger.error.assert_called_with("Snapshot network error: <urlopen error Network Error>")

    def test_cmd_snapshot_generic_error(self):
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_run = MagicMock()
        mock_run_result = MagicMock()
        mock_run_result.returncode = 0
        mock_run_result.stdout = "true"
        mock_run.return_value = mock_run_result

        mock_urlopen = MagicMock(side_effect=Exception("Generic Error"))
        args = MagicMock()
        args.output = "snap.jpg"

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(camera_allow_streamer=True),
            patch("sys.exit", side_effect=SystemExit(5)),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)
        mock_logger.error.assert_called_with("Snapshot failed: Generic Error")

    def test_cmd_snapshot_pin_mismatch_fails_closed(self):
        """A pinned-cert mismatch during the direct grab must abort (exit 2)
        without ever touching the Docker streamer fallback — otherwise the
        streamer would connect to the printer ignoring the pin (silent
        downgrade of an explicit security control)."""
        from bambu_cli.protocols.camera import _CameraPinMismatch
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_run = MagicMock()
        mock_urlopen = MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        def _grab(printer):
            raise _CameraPinMismatch("Certificate fingerprint mismatch: expected aa, got bb")

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        # Never fell back to the streamer.
        mock_run.assert_not_called()
        mock_urlopen.assert_not_called()
        self.assertTrue(any("does not match pinned fingerprint" in c[0][0] for c in mock_logger.error.call_args_list))

    def test_cmd_snapshot_ssl_error_with_pin_configured_fails_closed(self):
        """When a cert pin IS configured, an ssl.SSLError from the direct TLS
        grab (e.g. a handshake failure caused by an active MITM interfering
        with the port-6000 connection) must abort instead of silently falling
        back to the unpinned Docker streamer -- otherwise an attacker could
        defeat the pin simply by breaking the handshake rather than presenting
        a mismatched certificate."""
        import ssl as ssl_mod

        from bambu_cli.commands import cmd_snapshot
        from bambu_cli.context import RuntimeContext, Settings

        mock_logger = MagicMock()
        mock_run = MagicMock()
        mock_urlopen = MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        def _grab(printer):
            raise ssl_mod.SSLError("handshake failure")

        ctx = RuntimeContext(settings=Settings(cert_fingerprint="aa" * 32, insecure_tls=False))

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                ctx=ctx,
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        # Never fell back to the streamer.
        mock_run.assert_not_called()
        mock_urlopen.assert_not_called()
        self.assertTrue(
            any("TLS error with a cert pin configured" in c[0][0] for c in mock_logger.error.call_args_list)
        )

    def test_cmd_snapshot_ssl_error_without_pin_fails_closed_by_default(self):
        """No pin and no streamer opt-in: an ssl.SSLError must abort, not Docker."""
        import ssl as ssl_mod

        from bambu_cli.commands import cmd_snapshot
        from bambu_cli.context import Settings as _Settings

        mock_logger, mock_run, mock_urlopen = MagicMock(), MagicMock(), MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        def _grab(printer):
            raise ssl_mod.SSLError("no pin configured")

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(cert_fingerprint=None, insecure_tls=False),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_run.assert_not_called()
        mock_urlopen.assert_not_called()
        self.assertTrue(
            any("camera_allow_streamer" in c[0][0] for c in mock_logger.error.call_args_list),
            "refusal must name the opt-in so X1 users can find it",
        )
        self.assertFalse(_Settings().camera_allow_streamer)

    def test_cmd_snapshot_ssl_error_without_pin_uses_streamer_when_opted_in(self):
        """The same ssl.SSLError falls through to Docker only when opted in."""
        import ssl as ssl_mod

        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_subproc = MagicMock(
            side_effect=[
                MagicMock(returncode=1),
                MagicMock(returncode=0),
                MagicMock(returncode=0),
            ]
        )
        mock_response = MagicMock()
        mock_response.read.side_effect = [b"image data", b""]
        mock_urlopen = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_response
        mock_sleep = MagicMock()
        mock_load_access = MagicMock(return_value="MOCK_CODE")

        def _grab(printer):
            raise ssl_mod.SSLError("no pin configured")

        args = MagicMock()
        args.output = "snap.jpg"

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(cert_fingerprint=None, insecure_tls=False, camera_allow_streamer=True),
            patch("os.path.exists", return_value=True),
            patch("os.fdopen", mock_open()),
            patch("os.unlink"),
            patch("os.path.getsize", return_value=2048),
            patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
            patch("builtins.open", new_callable=mock_open),
        ):
            cmd_snapshot(
                args,
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_subproc,
                access_code_loader=mock_load_access,
                urlopen=mock_urlopen,
                sleep=mock_sleep,
            )

        mock_subproc.assert_called()

    # --- camera_direct_only: the streamer fallback is refused entirely. ---
    # SECURITY.md promises this option closes the two accepted camera residuals (the
    # no-pin-configured fallback, and the non-TLS port-6000 failure fallback). The
    # load-bearing assertion in each test below is that the docker/urlopen fakes were
    # NEVER CALLED -- asserting only the exit code would still pass if the streamer ran.

    def _direct_only_ctx(self, **overrides):
        from bambu_cli.context import RuntimeContext, Settings

        return RuntimeContext(settings=Settings(camera_direct_only=True, **overrides))

    def _assert_direct_only_refusal(self, cm, mock_run, mock_urlopen, mock_logger):
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        # Never reached the streamer: no docker call, no HTTP request.
        mock_run.assert_not_called()
        mock_urlopen.assert_not_called()
        self.assertTrue(
            any("camera_direct_only" in c[0][0] for c in mock_logger.error.call_args_list),
            "refusal message must name camera_direct_only so the user can find the cause",
        )

    def test_cmd_snapshot_direct_only_no_pin_ssl_error_fails_closed(self):
        """Residual 1: with no pin configured an ssl.SSLError normally falls through
        to the unpinned streamer. camera_direct_only must refuse instead."""
        import ssl as ssl_mod

        from bambu_cli.commands import cmd_snapshot

        mock_logger, mock_run, mock_urlopen = MagicMock(), MagicMock(), MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        def _grab(printer):
            raise ssl_mod.SSLError("no pin configured")

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                ctx=self._direct_only_ctx(cert_fingerprint=None, insecure_tls=False),
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self._assert_direct_only_refusal(cm, mock_run, mock_urlopen, mock_logger)

    def test_cmd_snapshot_direct_only_network_error_fails_closed(self):
        """Residual 2: a non-TLS port-6000 failure (refused/reset/timeout, which an
        on-path attacker can induce) falls back even with a pin configured, because
        X1-series printers legitimately refuse that port. camera_direct_only must
        refuse instead."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger, mock_run, mock_urlopen = MagicMock(), MagicMock(), MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        def _grab(printer):
            raise ConnectionRefusedError("connection refused")

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                ctx=self._direct_only_ctx(cert_fingerprint="aa" * 32, insecure_tls=False),
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self._assert_direct_only_refusal(cm, mock_run, mock_urlopen, mock_logger)

    def test_cmd_snapshot_direct_only_none_frame_fails_closed(self):
        """The silent route: the grab returns no frame and raises nothing at all
        (desynced stream, or 30 headers with no valid JPEG on an otherwise verified
        connection). Today that downgrades to the unpinned streamer without any error,
        which is the easiest case to miss."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger, mock_run, mock_urlopen = MagicMock(), MagicMock(), MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                ctx=self._direct_only_ctx(cert_fingerprint="aa" * 32, insecure_tls=False),
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self._assert_direct_only_refusal(cm, mock_run, mock_urlopen, mock_logger)

    def test_cmd_snapshot_direct_only_pin_mismatch_keeps_specific_message(self):
        """A pin mismatch must keep its own, more specific message rather than being
        swallowed by the generic direct-only refusal."""
        from bambu_cli.protocols.camera import _CameraPinMismatch
        from bambu_cli.commands import cmd_snapshot

        mock_logger, mock_run, mock_urlopen = MagicMock(), MagicMock(), MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"

        def _grab(printer):
            raise _CameraPinMismatch("Certificate fingerprint mismatch: expected aa, got bb")

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                ctx=self._direct_only_ctx(cert_fingerprint="aa" * 32, insecure_tls=False),
                grab_frame=_grab,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_run.assert_not_called()
        mock_urlopen.assert_not_called()
        self.assertTrue(any("does not match pinned fingerprint" in c[0][0] for c in mock_logger.error.call_args_list))

    def test_cmd_snapshot_direct_only_direct_success_unaffected(self):
        """The happy path is untouched: a successful direct grab still saves the
        snapshot and reports method=direct."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger, mock_run, mock_urlopen = MagicMock(), MagicMock(), MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"
        args.json = False

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
            patch("os.path.getsize", return_value=2048),
        ):
            cmd_snapshot(
                args,
                ctx=self._direct_only_ctx(cert_fingerprint="aa" * 32, insecure_tls=False),
                grab_frame=lambda printer: b"\xff\xd8\xfffakejpeg",
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
            )

        # Saved via the direct path; the streamer was never involved.
        mock_run.assert_not_called()
        mock_urlopen.assert_not_called()

    def test_cmd_snapshot_start_container(self):
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        # 1st call: docker inspect (returns not running)
        # 2nd call: docker rm
        # 3rd call: docker run
        mock_subproc = MagicMock(
            side_effect=[
                MagicMock(returncode=1),  # inspect fails
                MagicMock(returncode=0),  # rm
                MagicMock(returncode=0),  # run
            ]
        )
        mock_load_access = MagicMock(return_value="MOCK_CODE")

        mock_response = MagicMock()
        mock_response.read.side_effect = [b"image data", b""]
        mock_urlopen = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_response
        mock_sleep = MagicMock()

        args = MagicMock()
        args.output = "snap.jpg"

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(camera_allow_streamer=True),
            patch("os.path.exists", return_value=True),
            patch("os.fdopen", mock_open()),
            patch("os.unlink"),
            patch("os.path.getsize", return_value=2048),
            patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
            patch("builtins.open", new_callable=mock_open),
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_subproc,
                access_code_loader=mock_load_access,
                urlopen=mock_urlopen,
                sleep=mock_sleep,
            )

        self.assertTrue(any("🔄 Starting camera streamer..." in call[0][0] for call in mock_logger.info.call_args_list))
        self.assertTrue(
            any("✅ Snapshot saved: snap.jpg (2KB)" in call[0][0] for call in mock_logger.info.call_args_list)
        )

        # Verify docker run was called
        run_call = [call for call in mock_subproc.call_args_list if "run" in call[0][0]][0]
        self.assertIn("bambu_camera", run_call[0][0])
        self.assertIn("-e", run_call[0][0])
        self.assertIn("PRINTER_ACCESS_CODE", run_call[0][0])

    def test_cmd_snapshot_invalid_camera_port_aborts(self):
        """A malformed camera_port must be rejected with a clear config error
        before any docker command runs."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_run = MagicMock()
        args = MagicMock()
        args.output = "snap.jpg"
        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            settings_ctx(camera_port="not-a-port", camera_allow_streamer=True),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=MagicMock(),
            )
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 1)
        mock_run.assert_not_called()
        self.assertTrue(any("Invalid camera_port" in c[0][0] for c in mock_logger.error.call_args_list))

    def test_cmd_snapshot_non_loopback_bind_warns(self):
        """A camera_port that publishes on a non-loopback interface warns the
        user that the printer camera is exposed to the network."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout="true"))  # already running
        mock_response = MagicMock()
        mock_response.read.return_value = b"img"
        mock_urlopen = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_response
        args = MagicMock()
        args.output = "snap.jpg"
        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
            patch("os.path.getsize", return_value=1024),
            settings_ctx(camera_port="0.0.0.0:1985:1984", camera_allow_streamer=True),
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
                sleep=MagicMock(),
            )
        self.assertTrue(any("non-loopback" in c[0][0] for c in mock_logger.warning.call_args_list))

    def test_cmd_snapshot_running_container_exposed_warns(self):
        """When the configured port is loopback but a *pre-existing* container is
        still bound to a non-loopback interface, warn to recreate it using a
        single docker inspect subprocess."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_run = MagicMock(
            return_value=MagicMock(
                returncode=0,
                stdout='true\n{"1984/tcp":[{"HostIp":"0.0.0.0","HostPort":"1985"}]}\n',
            )
        )
        mock_response = MagicMock()
        mock_response.read.return_value = b"img"
        mock_urlopen = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_response
        args = MagicMock()
        args.output = "snap.jpg"
        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
            patch("os.path.getsize", return_value=1024),
            settings_ctx(camera_port="127.0.0.1:1985:1984", camera_allow_streamer=True),
        ):
            cmd_snapshot(
                args,
                grab_frame=lambda printer: None,
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
                sleep=MagicMock(),
            )
        self.assertEqual(mock_run.call_count, 1)
        self.assertTrue(any("docker rm -f" in c[0][0] for c in mock_logger.warning.call_args_list))

    def test_cmd_snapshot_rtsp_models_skip_direct_probe(self):
        """All 9 RTSP-only models (direct_camera=False) must skip the port-6000
        direct probe entirely (0 calls to grab_frame) and go straight to the streamer."""
        from bambu_cli.commands import cmd_snapshot
        from bambu_cli.printer_models import PRINTER_MODELS

        rtsp_models = [key for key, m in PRINTER_MODELS.items() if not m.direct_camera]
        self.assertEqual(len(rtsp_models), 9)

        valid_jpeg = b"\xff\xd8" + b"\x00" * 32 + b"\xff\xd9"
        for model_key in rtsp_models:
            with self.subTest(model=model_key):
                mock_grab = MagicMock(return_value=valid_jpeg)
                mock_run = MagicMock(
                    return_value=MagicMock(
                        returncode=0,
                        stdout='true\n{"1984/tcp":[{"HostIp":"127.0.0.1","HostPort":"1985"}]}\n',
                    )
                )
                mock_response = MagicMock(status=200)
                mock_response.read.return_value = valid_jpeg
                mock_urlopen = MagicMock()
                mock_urlopen.return_value.__enter__.return_value = mock_response
                args = MagicMock(output="snap.jpg", json=False, unique=False, allow_camera_streamer=False)

                with (
                    patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                    patch("bambu_cli.commands.snapshot._write_snapshot_atomic") as mock_write,
                    patch("os.path.getsize", return_value=len(valid_jpeg)),
                    settings_ctx(printer_model=model_key, camera_allow_streamer=True),
                ):
                    cmd_snapshot(
                        args,
                        grab_frame=mock_grab,
                        which=lambda name: "/usr/bin/docker",
                        subprocess_run=mock_run,
                        urlopen=mock_urlopen,
                        sleep=MagicMock(),
                    )

                mock_grab.assert_not_called()
                self.assertEqual(mock_run.call_count, 1)
                self.assertEqual(mock_urlopen.call_count, 1)
                mock_write.assert_called_once()
                self.assertEqual(mock_write.call_args[0][1], valid_jpeg)

    def test_cmd_snapshot_direct_and_unknown_models_still_probe_direct(self):
        """Direct-camera models and unknown/unset printer_model values must still
        attempt the port-6000 direct grab."""
        from bambu_cli.commands import cmd_snapshot
        from bambu_cli.printer_models import PRINTER_MODELS

        direct_models = [key for key, m in PRINTER_MODELS.items() if m.direct_camera]
        self.assertEqual(set(direct_models), {"P1P", "P1S", "A1", "A1M", "A2L"})
        valid_jpeg = b"\xff\xd8" + b"\x11" * 16 + b"\xff\xd9"

        for model_value in [*direct_models, "", "UNKNOWN_FUTURE_MODEL", None]:
            with self.subTest(model=model_value):
                mock_grab = MagicMock(return_value=valid_jpeg)
                mock_run = MagicMock()
                args = MagicMock(output="snap.jpg", json=False, unique=False)
                with (
                    patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                    patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
                    patch("os.path.getsize", return_value=len(valid_jpeg)),
                    settings_ctx(printer_model=model_value),
                ):
                    cmd_snapshot(
                        args,
                        grab_frame=mock_grab,
                        which=lambda name: "/usr/bin/docker",
                        subprocess_run=mock_run,
                        urlopen=MagicMock(),
                    )
                self.assertEqual(mock_grab.call_count, 1)
                mock_run.assert_not_called()

    def test_cmd_snapshot_rtsp_model_respects_streamer_refusal_guardrails(self):
        """Skipping the direct probe for an RTSP model must still enforce
        opt-in streamer refusal and camera_direct_only without touching Docker."""
        from bambu_cli.commands import cmd_snapshot

        for label, extra_settings, expected_substring in [
            ("opt_in_required", {"camera_allow_streamer": False, "camera_direct_only": False}, "camera_allow_streamer"),
            ("direct_only", {"camera_allow_streamer": True, "camera_direct_only": True}, "camera_direct_only"),
        ]:
            with self.subTest(case=label):
                mock_logger = MagicMock()
                mock_grab = MagicMock()
                mock_run = MagicMock()
                mock_urlopen = MagicMock()
                args = MagicMock(output="snap.jpg", json=False, unique=False, allow_camera_streamer=False)

                with (
                    patch("bambu_cli.logging_utils._BACKEND", mock_logger),
                    settings_ctx(printer_model="X1C", **extra_settings),
                    self.assertRaises((SystemExit, BambuError)) as cm,
                ):
                    cmd_snapshot(
                        args,
                        grab_frame=mock_grab,
                        which=lambda name: "/usr/bin/docker",
                        subprocess_run=mock_run,
                        urlopen=mock_urlopen,
                    )

                self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
                mock_grab.assert_not_called()
                mock_run.assert_not_called()
                mock_urlopen.assert_not_called()
                error_msgs = [c[0][0] for c in mock_logger.error.call_args_list]
                self.assertTrue(any("RTSP" in m for m in error_msgs))
                self.assertTrue(any(expected_substring in m for m in error_msgs))

    def test_cmd_snapshot_cold_start_reuses_valid_readiness_jpeg(self):
        """On a cold start, when the readiness poll returns HTTP 200 with a valid
        JPEG, reuse that frame and issue only 1 HTTP GET."""
        import io
        import json as json_mod
        import tempfile
        from bambu_cli.commands import cmd_snapshot

        valid_jpeg = b"\xff\xd8" + b"\x42" * 64 + b"\xff\xd9"
        mock_subproc = MagicMock(
            side_effect=[
                MagicMock(returncode=1, stdout=""),  # inspect: not running
                MagicMock(returncode=0, stdout=""),  # docker rm -f
                MagicMock(returncode=0, stdout=""),  # docker run -d
            ]
        )

        class _JpegResp(io.BytesIO):
            status = 200

        mock_urlopen = MagicMock(side_effect=lambda req, timeout=None: _JpegResp(valid_jpeg))
        mock_sleep = MagicMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            outpath = os.path.join(tmpdir, "cold.jpg")
            args = MagicMock(output=outpath, json=True, unique=False, allow_camera_streamer=True)
            stdout_buf = io.StringIO()
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                patch("sys.stdout", stdout_buf),
                settings_ctx(printer_model="X1C", camera_allow_streamer=True),
            ):
                cmd_snapshot(
                    args,
                    grab_frame=MagicMock(),
                    which=lambda name: "/usr/bin/docker",
                    subprocess_run=mock_subproc,
                    access_code_loader=lambda: "MOCK_CODE",
                    urlopen=mock_urlopen,
                    sleep=mock_sleep,
                )

            self.assertEqual(mock_urlopen.call_count, 1)
            mock_sleep.assert_not_called()
            with open(outpath, "rb") as fh:
                self.assertEqual(fh.read(), valid_jpeg)
            payload = json_mod.loads(stdout_buf.getvalue())
            self.assertEqual(payload["status"], "saved")
            self.assertEqual(payload["size_bytes"], len(valid_jpeg))
            self.assertEqual(payload["sha256"], hashlib.sha256(valid_jpeg).hexdigest())

    def test_cmd_snapshot_cold_start_readiness_oversized_aborts(self):
        """An oversized (> _MAX_SNAPSHOT_BYTES) readiness response must abort
        immediately with EXIT_NETWORK_ERROR and never issue a second fetch."""
        from bambu_cli.commands import cmd_snapshot
        from bambu_cli.commands import snapshot as snap_mod

        mock_logger = MagicMock()
        mock_subproc = MagicMock(
            side_effect=[
                MagicMock(returncode=1, stdout=""),  # inspect
                MagicMock(returncode=0, stdout=""),  # rm
                MagicMock(returncode=0, stdout=""),  # run
            ]
        )
        mock_resp = MagicMock(status=200)
        mock_resp.read.return_value = b"x" * 101
        mock_urlopen = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_resp
        args = MagicMock(output="snap.jpg", json=False, unique=False, allow_camera_streamer=True)

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            patch.object(snap_mod, "_MAX_SNAPSHOT_BYTES", 100),
            settings_ctx(printer_model="X1C", camera_allow_streamer=True),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_snapshot(
                args,
                grab_frame=MagicMock(),
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_subproc,
                access_code_loader=lambda: "MOCK_CODE",
                urlopen=mock_urlopen,
                sleep=MagicMock(),
            )

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertTrue(any("safety limit" in c[0][0] for c in mock_logger.error.call_args_list))

    def test_cmd_snapshot_cold_start_invalid_and_timeout_readiness_falls_back(self):
        """Empty bodies, non-JPEG bodies, and read timeouts during readiness
        polling must continue polling and fall back cleanly to the main
        DEFAULT_NETWORK_TIMEOUT capture request."""
        import tempfile
        from bambu_cli.commands import cmd_snapshot
        from bambu_cli.constants import DEFAULT_NETWORK_TIMEOUT

        fallback_jpeg = b"\xff\xd8" + b"\x99" * 24 + b"\xff\xd9"
        mock_subproc = MagicMock(
            side_effect=[
                MagicMock(returncode=1, stdout=""),  # inspect
                MagicMock(returncode=0, stdout=""),  # rm
                MagicMock(returncode=0, stdout=""),  # run
            ]
        )

        timeouts_seen = []

        class _PollResp:
            status = 200

            def __init__(self, payload=None, exc=None):
                self._payload = payload
                self._exc = exc

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

            def read(self, _n=-1):
                if self._exc is not None:
                    raise self._exc
                return self._payload

        def fake_urlopen(req, timeout=None):
            timeouts_seen.append(timeout)
            idx = len(timeouts_seen)
            if idx == 1:
                return _PollResp(payload=b"")  # empty
            if idx == 2:
                return _PollResp(payload=b"not-a-jpeg")  # invalid JPEG
            if idx == 3:
                return _PollResp(exc=TimeoutError("read timed out"))  # read timeout
            if idx <= 30:
                return _PollResp(payload=b"still warming up")  # non-JPEG until loop ends
            return _PollResp(payload=fallback_jpeg)  # main DEFAULT_NETWORK_TIMEOUT fetch

        with tempfile.TemporaryDirectory() as tmpdir:
            outpath = os.path.join(tmpdir, "fallback.jpg")
            args = MagicMock(output=outpath, json=False, unique=False, allow_camera_streamer=True)
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                settings_ctx(printer_model="X1C", camera_allow_streamer=True),
            ):
                cmd_snapshot(
                    args,
                    grab_frame=MagicMock(),
                    which=lambda name: "/usr/bin/docker",
                    subprocess_run=mock_subproc,
                    access_code_loader=lambda: "MOCK_CODE",
                    urlopen=fake_urlopen,
                    sleep=MagicMock(),
                )

            self.assertEqual(len(timeouts_seen), 31)
            self.assertEqual(timeouts_seen[-1], DEFAULT_NETWORK_TIMEOUT)
            with open(outpath, "rb") as fh:
                self.assertEqual(fh.read(), fallback_jpeg)

    def test_cmd_snapshot_warm_start_single_inspect_loopback_no_warning(self):
        """Warm start with a loopback-bound running container performs exactly 1
        docker inspect call and emits no exposure warning."""
        from bambu_cli.commands import cmd_snapshot

        mock_logger = MagicMock()
        mock_run = MagicMock(
            return_value=MagicMock(
                returncode=0,
                stdout='true\n{"1984/tcp":[{"HostIp":"127.0.0.1","HostPort":"1985"}]}\n',
            )
        )
        mock_response = MagicMock(status=200)
        mock_response.read.return_value = b"\xff\xd8\xff\xd9"
        mock_urlopen = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_response
        args = MagicMock(output="snap.jpg", json=False, unique=False)

        with (
            patch("bambu_cli.logging_utils._BACKEND", mock_logger),
            patch("bambu_cli.commands.snapshot._write_snapshot_atomic"),
            patch("os.path.getsize", return_value=4),
            settings_ctx(printer_model="P2S", camera_port="127.0.0.1:1985:1984", camera_allow_streamer=True),
        ):
            cmd_snapshot(
                args,
                grab_frame=MagicMock(),
                which=lambda name: "/usr/bin/docker",
                subprocess_run=mock_run,
                urlopen=mock_urlopen,
                sleep=MagicMock(),
            )

        self.assertEqual(mock_run.call_count, 1)
        inspect_cmd = mock_run.call_args[0][0]
        self.assertIn("{{json .State.Running}}\n{{json .NetworkSettings.Ports}}", inspect_cmd)
        mock_logger.warning.assert_not_called()

