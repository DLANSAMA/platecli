"""Upload command: path validation, size/name limits, and the resume/retry path.

One module per command surface, so a failure names the command it broke."""

import ftplib

from tests.bambu_test_base import *  # noqa: F401,F403


class TestBambuCmdUploadEdgeCases(unittest.TestCase):
    def _cwd_with_test_gcode(self):
        """Run in a temp dir holding a real test.gcode: upload reads it to check its temperatures."""
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir, True)
        with open(os.path.join(workdir, "test.gcode"), "w", encoding="utf-8") as fh:
            fh.write("G28\nM104 S220\nM140 S60\n")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(workdir)

    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_upload_invalid_filepath(self, mock_exit, mock_logger):
        from bambu_cli.commands import cmd_upload

        args = MagicMock()
        args.file = "-invalid.gcode"
        mock_exit.side_effect = SystemExit(3)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_upload(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertIn("Invalid filepath", str(cm.exception))

    @patch("os.path.exists")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_upload_file_not_found(self, mock_exit, mock_logger, mock_exists):
        from bambu_cli.commands import cmd_upload

        mock_exists.return_value = False
        args = MagicMock()
        args.file = "missing.gcode"
        mock_exit.side_effect = SystemExit(3)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_upload(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertIn("File not found", str(cm.exception))

    @patch("os.path.exists")
    @patch("os.path.getsize")
    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_upload_dry_run_success(self, mock_logger, mock_get_printer, mock_getsize, mock_exists):
        from bambu_cli.commands import cmd_upload

        self._cwd_with_test_gcode()

        mock_exists.return_value = True
        mock_getsize.return_value = 1024
        args = MagicMock()
        args.file = "test.gcode"
        args.dry_run = True

        mock_ftp = MagicMock()
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        # cmd_upload asks the printer what it is printing before replacing a file;
        # answer locally instead of attempting a real MQTT connection.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer

        cmd_upload(args)
        mock_logger.info.assert_any_call("   ✅ Printer reachable.")
        mock_logger.info.assert_any_call("   ✅ Local file test.gcode exists (1KB)")

    @patch("os.path.exists")
    @patch("os.path.getsize")
    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_upload_dry_run_fail(self, mock_exit, mock_logger, mock_get_printer, mock_getsize, mock_exists):
        from bambu_cli.commands import cmd_upload

        self._cwd_with_test_gcode()

        mock_exists.return_value = True
        mock_getsize.return_value = 1024
        args = MagicMock()
        args.file = "test.gcode"
        args.dry_run = True

        mock_get_ftp = MagicMock(side_effect=OSError("FTP Error"))
        printer = _test_printer()
        # cmd_upload asks the printer what it is printing before replacing a file;
        # answer locally instead of attempting a real MQTT connection.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer
        mock_exit.side_effect = SystemExit(2)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_upload(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        # The dry-run now surfaces the real cause instead of a fixed, misleading
        # "Could not reach printer." (a cert-pin mismatch must be distinguishable
        # from an off printer) — see fix/audit-cli-json-camera.
        self.assertIn("FTP Error", str(cm.exception))

    @patch("os.path.exists")
    @patch("os.path.getsize")
    @patch("time.sleep")
    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.printer.logger")
    @patch("builtins.open", new_callable=mock_open)
    def test_cmd_upload_resume_offset(
        self, mock_file, mock_logger, mock_get_printer, mock_sleep, mock_getsize, mock_exists
    ):
        from bambu_cli.commands import cmd_upload

        mock_exists.return_value = True
        mock_getsize.return_value = 2048
        args = MagicMock()
        args.file = "test.gcode"
        args.dry_run = False

        mock_ftp1 = MagicMock()
        mock_ftp1.storbinary.side_effect = OSError("Upload interrupted")
        mock_ftp1.size.return_value = 1024

        mock_ftp2 = MagicMock()
        mock_ftp2.size.return_value = 2048

        mock_get_ftp = MagicMock(
            side_effect=[
                MagicMock(__enter__=MagicMock(return_value=mock_ftp1)),
                MagicMock(__enter__=MagicMock(return_value=mock_ftp1)),
                MagicMock(__enter__=MagicMock(return_value=mock_ftp2)),
            ]
        )
        printer = _test_printer()
        # cmd_upload asks the printer what it is printing before replacing a file;
        # answer locally instead of attempting a real MQTT connection.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer

        cmd_upload(args)

        mock_logger.info.assert_any_call("🔄 Resuming from 1KB...")
        mock_file().seek.assert_called_with(1024)
        stor = mock_ftp2.storbinary.call_args
        self.assertRegex(stor.args[0], r"^STOR /model/plate-upload-[0-9a-f]+\.part$")
        self.assertEqual(stor.kwargs["rest"], 1024)
        mock_ftp2.rename.assert_called_once_with(stor.args[0].split(" ", 1)[1], "/model/test.gcode")

    @patch("os.path.exists")
    @patch("os.path.getsize")
    @patch("time.sleep")
    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    @patch("builtins.open", new_callable=mock_open)
    def test_cmd_upload_max_retries_exhausted(
        self, mock_file, mock_exit, mock_logger, mock_get_printer, mock_sleep, mock_getsize, mock_exists
    ):
        from bambu_cli.commands import cmd_upload

        mock_exists.return_value = True
        mock_getsize.return_value = 2048
        args = MagicMock()
        args.file = "test.gcode"
        args.dry_run = False

        mock_ftp = MagicMock()
        mock_ftp.storbinary.side_effect = OSError("Upload always fails")
        mock_ftp.size.side_effect = OSError("Can't get size")

        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        # cmd_upload asks the printer what it is printing before replacing a file;
        # answer locally instead of attempting a real MQTT connection.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer
        mock_exit.side_effect = SystemExit(2)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_upload(args)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        self.assertIn("Upload failed", str(cm.exception))


class TestBambuUploadRetry(unittest.TestCase):
    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.printer.logger")
    @patch("os.path.exists")
    @patch("os.path.getsize")
    @patch("builtins.open", new_callable=mock_open)
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("time.sleep")
    def test_cmd_upload_retry_success(
        self, mock_sleep, mock_logger, mock_file_open, mock_getsize, mock_exists, mock_printer_logger, mock_get_printer
    ):
        from bambu_cli.commands import cmd_upload

        args = MagicMock()
        args.file = "test.3mf"
        args.dry_run = False

        mock_exists.return_value = True
        mock_getsize.return_value = 2048
        # open() is mocked and test.3mf is not on disk; the heater scan is
        # covered by test_presliced_heater_limits.py, so pass it here.
        heater_scan = patch("bambu_cli.commands.files.file_heater_problem", return_value=None)
        heater_scan.start()
        self.addCleanup(heater_scan.stop)

        mock_ftp = MagicMock()
        # Fail once, then succeed
        mock_ftp.storbinary.side_effect = [OSError("Timeout"), None]
        # First size() call is the mid-failure resume probe (mismatch keeps
        # uploaded_bytes at 0); second is the post-success verification.
        temp_sizes = iter([0, 2048])

        def _size(path):
            if "plate-upload-" not in path:
                raise ftplib.error_perm("550 No such file")
            return next(temp_sizes)

        mock_ftp.size.side_effect = _size
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        # cmd_upload asks the printer what it is printing before replacing a file;
        # answer locally instead of attempting a real MQTT connection.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer

        cmd_upload(args)

        self.assertEqual(mock_ftp.storbinary.call_count, 2)
        self.assertTrue(
            any("⚠️ Upload attempt 1 failed" in call[0][0] for call in mock_printer_logger.warning.call_args_list)
        )
        self.assertTrue(
            any("✅ Uploaded test.3mf to printer" in call[0][0] for call in mock_logger.info.call_args_list)
        )


class TestBambuCmdUploadValidationAndProgress(unittest.TestCase):
    def _make_args(self, file_path, *, dry_run=False, json_mode=False, progress=True):
        args = MagicMock()
        args.file = file_path
        args.dry_run = dry_run
        args.json = json_mode
        args.progress = progress
        args.heater_verified_path = None
        args.heater_verified_fingerprint = None
        args.network_timeout = None
        args.upload_timeout = None
        return args

    def test_cmd_upload_rejects_directory_input(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_FILE_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            args = self._make_args(tmpdir)
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_upload(args)
        self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")

    def test_cmd_upload_rejects_unsafe_remote_name(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_FILE_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            bad = os.path.join(tmpdir, "bad$name.gcode")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("G28\n")
            args = self._make_args(bad)
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_upload(args)
        self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")
        self.assertIn("unsafe name", str(cm.exception))

    def test_cmd_upload_rejects_non_print_ready_extension(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_FILE_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            stl = os.path.join(tmpdir, "part.stl")
            with open(stl, "w", encoding="utf-8") as fh:
                fh.write("solid part\n")
            args = self._make_args(stl)
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_upload(args)
        self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")
        self.assertIn("expected a printer-ready file", str(cm.exception))

    def test_cmd_upload_getsize_oserror(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_FILE_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            gcode = os.path.join(tmpdir, "part.gcode")
            with open(gcode, "w", encoding="utf-8") as fh:
                fh.write("G28\n")
            args = self._make_args(gcode)
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                patch("os.path.getsize", side_effect=OSError("stat failed")),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_upload(args)
        self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")
        self.assertIn("Could not read file size", str(cm.exception))

    def test_cmd_upload_rejects_empty_file(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_FILE_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            empty = os.path.join(tmpdir, "empty.gcode")
            with open(empty, "wb"):
                pass
            args = self._make_args(empty)
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_upload(args)
        self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")
        self.assertEqual(cm.exception.extra.get("bytes"), 0)
        self.assertIn("empty file", str(cm.exception))

    def test_cmd_upload_dry_run_ssl_error_pin_hint_and_json_ok(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_NETWORK_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            gcode = os.path.join(tmpdir, "part.gcode")
            with open(gcode, "w", encoding="utf-8") as fh:
                fh.write("G28\n")

            printer = _test_printer()
            printer.get_ftp_client = MagicMock(side_effect=ssl.SSLError("fingerprint mismatch"))
            ctx = MagicMock()
            ctx.printer.return_value = printer
            args = self._make_args(gcode, dry_run=True, json_mode=True)

            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_upload(args, ctx=ctx)

            self.assertEqual(cm.exception.exit_code, EXIT_NETWORK_ERROR)
            self.assertEqual(cm.exception.failed_step, "dry_run")
            self.assertIn("cert_fingerprint", str(cm.exception))

            ok_ftp = MagicMock()
            ok_ftp.__enter__.return_value = MagicMock()
            printer.get_ftp_client = MagicMock(return_value=ok_ftp)
            buf = io.StringIO()
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                patch("sys.stdout", buf),
            ):
                cmd_upload(args, ctx=ctx)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "dry_run_ok")
            self.assertEqual(payload["command"], "upload")
            self.assertFalse(payload["uploaded"])
            self.assertEqual(payload["remote_name"], "part.gcode")

    def test_cmd_upload_rich_progress_restart_reset_and_add_task_cleanup(self):
        from bambu_cli.commands import cmd_upload

        events = []

        class _FakeProgress:
            def __init__(self, *a, **k):
                self.raise_on_add_task = False

            def start(self):
                events.append(("start",))

            def add_task(self, desc, total=None):
                events.append(("add_task", total))
                if self.raise_on_add_task:
                    raise RuntimeError("rich terminal failure")
                return 7

            def update(self, task_id, **kwargs):
                events.append(("update", task_id, kwargs))

            def stop(self):
                events.append(("stop",))

        with tempfile.TemporaryDirectory() as tmpdir:
            gcode = os.path.join(tmpdir, "part.gcode")
            with open(gcode, "wb") as fh:
                fh.write(b"G28\n" * 25)  # 100 bytes
            filesize = os.path.getsize(gcode)

            printer = _test_printer()
            printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
            printer.storage_layout = MagicMock(return_value="/model/")
            printer.last_size_verified = True

            def _fake_upload(local_path, remote_path, timeout=None, progress_callback=None, on_resume=None):
                # Partial attempt sends 60 bytes, then restarts from 0 with on_resume(0),
                # then sends full 100 bytes plus an extra chunk to verify delta clamping.
                progress_callback(b"a" * 60)
                on_resume(0)
                progress_callback(b"b" * 70)
                progress_callback(b"c" * 50)
                return True

            printer.upload_file = _fake_upload
            ctx = MagicMock()
            ctx.printer.return_value = printer
            args = self._make_args(gcode, json_mode=False, progress=True)

            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                patch("sys.stdout.isatty", return_value=True),
                patch("rich.progress.Progress", _FakeProgress),
            ):
                cmd_upload(args, ctx=ctx)

            self.assertIn(("start",), events)
            self.assertIn(("add_task", filesize), events)
            self.assertIn(("stop",), events)
            updates = [e[2] for e in events if e[0] == "update"]
            self.assertEqual(
                updates,
                [
                    {"advance": 60},
                    {"completed": 0},
                    {"advance": 70},
                    {"advance": filesize - 70},
                ],
            )

            # Verify progress.stop() still runs if progress.add_task() raises.
            events.clear()

            class _FailingAddTaskProgress(_FakeProgress):
                def __init__(self, *a, **k):
                    super().__init__(*a, **k)
                    self.raise_on_add_task = True

            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                patch("sys.stdout.isatty", return_value=True),
                patch("rich.progress.Progress", _FailingAddTaskProgress),
                self.assertRaises(RuntimeError),
            ):
                cmd_upload(args, ctx=ctx)

            self.assertEqual(events, [("start",), ("add_task", filesize), ("stop",)])

    def test_cmd_upload_control_progress_restart_from_zero_clamped(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.operation import OperationControl

        reported = []
        ctrl = OperationControl(on_progress=lambda stage, pct, detail: reported.append((stage, pct, detail)))

        with tempfile.TemporaryDirectory() as tmpdir:
            gcode = os.path.join(tmpdir, "part.gcode")
            with open(gcode, "wb") as fh:
                fh.write(b"G28\n" * 25)  # 100 bytes

            printer = _test_printer()
            printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
            printer.storage_layout = MagicMock(return_value="/model/")
            printer.last_size_verified = True

            def _fake_upload(local_path, remote_path, timeout=None, progress_callback=None, on_resume=None):
                progress_callback(b"x" * 60)
                on_resume(0)
                progress_callback(b"y" * 40)
                progress_callback(b"z" * 100)
                return True

            printer.upload_file = _fake_upload
            ctx = MagicMock()
            ctx.printer.return_value = printer
            args = self._make_args(gcode, json_mode=False, progress=True)

            with patch("bambu_cli.logging_utils._BACKEND", MagicMock()):
                cmd_upload(args, ctx=ctx, control=ctrl)

        self.assertEqual(
            reported,
            [
                ("Uploading", 0, "part.gcode"),
                ("Uploading", 60, "part.gcode"),
                ("Uploading", 0, "part.gcode"),
                ("Uploading", 40, "part.gcode"),
                ("Uploading", 100, "part.gcode"),
            ],
        )

    def test_cmd_upload_json_success_and_failure_reasons(self):
        from bambu_cli.commands import cmd_upload
        from bambu_cli.constants import EXIT_NETWORK_ERROR

        with tempfile.TemporaryDirectory() as tmpdir:
            gcode = os.path.join(tmpdir, "part.gcode")
            with open(gcode, "w", encoding="utf-8") as fh:
                fh.write("G28\n")

            printer = _test_printer()
            printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
            printer.storage_layout = MagicMock(return_value="/model/")
            printer.last_size_verified = True
            printer.upload_file = MagicMock(return_value=True)
            ctx = MagicMock()
            ctx.printer.return_value = printer
            args = self._make_args(gcode, json_mode=True)

            buf = io.StringIO()
            with (
                patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                patch("sys.stdout", buf),
            ):
                cmd_upload(args, ctx=ctx)

            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "uploaded")
            self.assertTrue(payload["uploaded"])
            self.assertTrue(payload["size_verified"])

            cases = [
                ("timed out", 1, "Upload failed after 1 attempt: timed out"),
                ("timed out", 3, "Upload failed after 3 attempts: timed out"),
                ("broken pipe", 0, "Upload failed: broken pipe"),
                ("   ", 2, "Upload failed after 2 attempts."),
                (None, 0, "Upload failed."),
            ]
            for reason, attempts, expected_msg in cases:
                with self.subTest(reason=reason, attempts=attempts):
                    printer.upload_file = MagicMock(return_value=False)
                    printer.last_upload_error = reason
                    printer.last_upload_attempts = attempts
                    with (
                        patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
                        self.assertRaises(BambuError) as cm,
                    ):
                        cmd_upload(args, ctx=ctx)
                    self.assertEqual(cm.exception.exit_code, EXIT_NETWORK_ERROR)
                    self.assertEqual(cm.exception.failed_step, "upload")
                    self.assertEqual(str(cm.exception), expected_msg)
