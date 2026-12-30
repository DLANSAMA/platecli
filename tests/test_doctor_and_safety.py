from tests.bambu_test_base import *  # noqa: F401,F403
from bambu_cli.errors import BambuError
from tests.fake_3mf import minimal_3mf


class TestBambuDoctor(unittest.TestCase):
    @patch("bambu_cli.commands.doctor.load_config")
    @patch("sys.exit")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_config_load_fail(self, mock_logger, mock_exit, mock_load):
        from bambu_cli.commands import cmd_doctor
        from bambu_cli.errors import ConfigError

        mock_load.side_effect = ConfigError("config missing")

        with self.assertRaises(BambuError) as cm:
            cmd_doctor(MagicMock())

        self.assertEqual(cm.exception.exit_code, 1)
        mock_logger.error.assert_any_call("   ❌ config missing")

    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None)
    @patch("bambu_cli.commands.doctor.load_config")
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("sys.exit")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_mqtt_fail(self, mock_logger, mock_exit, mock_get_status, mock_load, mock_probe):
        from bambu_cli.commands import cmd_doctor

        mock_load.return_value = {"printer_ip": "1.2.3.4"}
        mock_get_status.return_value = None

        mock_exit.side_effect = SystemExit(2)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_doctor(MagicMock())

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_logger.error.assert_any_call(
            "   ❌ MQTT connection failed. Ensure printer at <redacted> is on and access code is correct."
        )

    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None)
    @patch("bambu_cli.commands.doctor.load_config")
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[])
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("sys.exit")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_ftps_fail(
        self, mock_logger, mock_exit, mock_get_ftp, _mock_get_ver, mock_get_status, mock_load, mock_probe
    ):
        from bambu_cli.commands import cmd_doctor

        mock_load.return_value = {"printer_ip": "1.2.3.4"}
        mock_get_status.return_value = {"hw_ver": "P1P"}

        mock_get_ftp.side_effect = OSError("FTPS Fail")

        mock_exit.side_effect = SystemExit(2)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_doctor(MagicMock())

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_logger.error.assert_any_call("   ❌ FTPS connection failed: FTPS Fail")

    @patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="a" * 64)
    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("builtins.open")
    def test_cmd_doctor_success(
        self, mock_file_open, mock_logger, mock_get_ftp, mock_get_status, mock_get_ver, mock_probe, _mock_slicer
    ):
        from bambu_cli.commands import cmd_doctor
        import tempfile

        args = MagicMock()
        args.output = None  # let the command fall back to its system-temp default

        import io

        original_open = io.open

        def custom_open(file, *args, **kwargs):
            if "config.json" in str(file):
                return original_open(mock_config_path, *args, **kwargs)
            return MagicMock()

        mock_file_open.side_effect = custom_open

        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00", "ams": {}}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()

        cmd_doctor(args)

        self.assertTrue(any("✅ All checks passed!" in call[0][0] for call in mock_logger.info.call_args_list))
        # Check that a file starting with printer_capabilities_ and ending in .json in tmpdir was opened
        any_caps_open = any(
            os.path.basename(call[0][0]).startswith("printer_capabilities_")
            and call[0][0].endswith(".json")
            and call[0][1] == "w"
            for call in mock_file_open.call_args_list
        )
        self.assertTrue(
            any_caps_open, "Expected a randomly generated printer_capabilities_*.json to be opened for writing"
        )

    @patch("bambu_cli.config.detect_profiles_dir", return_value=None)
    @patch("bambu_cli.config.detect_orca_slicer", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="a" * 64)
    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_missing_slicer_warns_and_exits_zero(
        self,
        mock_logger,
        mock_get_ftp,
        mock_get_status,
        mock_get_ver,
        mock_probe,
        _mock_detect_orca,
        _mock_detect_profiles,
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor

        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=True, output=os.path.join(td, "caps.json"))
            with patch("bambu_cli.utils.emit_json") as mock_emit:
                cmd_doctor(args)

        infos = [call[0][0] for call in mock_logger.info.call_args_list]
        warnings = [call[0][0] for call in mock_logger.warning.call_args_list]
        self.assertFalse(any("All checks passed!" in msg for msg in infos))
        self.assertTrue(any("OrcaSlicer" in msg and "plate setup" in msg for msg in warnings))
        self.assertTrue(any("Pre-sliced" in msg for msg in warnings))
        payload = mock_emit.call_args[0][0]
        self.assertEqual(payload["status"], "ok")
        self.assertIs(payload["slicer_ready"], False)
        self.assertIn("OrcaSlicer", payload["slicer_warning"])

    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="a" * 64)
    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("builtins.open")
    def test_cmd_doctor_honours_network_timeout(
        self, mock_file_open, mock_logger, mock_get_ftp, mock_get_status, mock_get_ver, mock_probe
    ):
        """--network-timeout is forwarded to printer.status() and get_ftp_client()."""
        from bambu_cli.commands import cmd_doctor
        import io

        args = MagicMock()
        args.output = None
        # Simulate --network-timeout 3
        args.network_timeout = 3.0

        original_open = io.open

        def custom_open(file, *args, **kwargs):
            if "config.json" in str(file):
                return original_open(mock_config_path, *args, **kwargs)
            return MagicMock()

        mock_file_open.side_effect = custom_open
        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()

        cmd_doctor(args)

        # Verify get_status was called with timeout=3.0 and retries=0
        call_kwargs = mock_get_status.call_args
        self.assertEqual(call_kwargs.kwargs.get("timeout") or call_kwargs[1].get("timeout"), 3.0)
        self.assertEqual(call_kwargs.kwargs.get("retries", call_kwargs[1].get("retries")), 0)
        ftp_kwargs = mock_get_ftp.call_args
        self.assertEqual(ftp_kwargs.kwargs.get("timeout") or ftp_kwargs[1].get("timeout"), 3.0)


class TestOfferPinFingerprint(unittest.TestCase):
    """The doctor cert-fingerprint auto-pin offer (1.3)."""

    FP = "a" * 64

    def setUp(self):
        import tempfile

        self.tmpdir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.tmpdir, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({"printer_ip": "1.2.3.4", "serial": "MOCK"}, f)

    def _read_config(self):
        with open(self.config_path, encoding="utf-8") as f:
            return json.load(f)

    def test_json_mode_never_prompts_or_writes(self):
        from bambu_cli.commands import _offer_pin_fingerprint

        with patch("builtins.input") as mock_input:
            result = _offer_pin_fingerprint(self.FP, self.config_path, json_mode=True, interactive=True)
        self.assertFalse(result)
        mock_input.assert_not_called()
        self.assertNotIn("cert_fingerprint", self._read_config())

    def test_non_interactive_never_prompts_or_writes(self):
        from bambu_cli.commands import _offer_pin_fingerprint

        with patch("builtins.input") as mock_input:
            result = _offer_pin_fingerprint(self.FP, self.config_path, json_mode=False, interactive=False)
        self.assertFalse(result)
        mock_input.assert_not_called()
        self.assertNotIn("cert_fingerprint", self._read_config())

    def test_decline_leaves_config_untouched(self):
        from bambu_cli.commands import _offer_pin_fingerprint

        with patch("builtins.input", return_value="n"):
            result = _offer_pin_fingerprint(self.FP, self.config_path, json_mode=False, interactive=True)
        self.assertFalse(result)
        self.assertNotIn("cert_fingerprint", self._read_config())

    def test_accept_pins_fingerprint_and_preserves_config(self):
        from bambu_cli.commands import _offer_pin_fingerprint

        with patch("builtins.input", return_value="y"):
            result = _offer_pin_fingerprint(self.FP, self.config_path, json_mode=False, interactive=True)
        self.assertTrue(result)
        cfg = self._read_config()
        self.assertEqual(cfg["cert_fingerprint"], self.FP)
        # Existing keys survive the read-modify-write.
        self.assertEqual(cfg["printer_ip"], "1.2.3.4")
        if os.name != "nt":
            import stat

            mode = stat.S_IMODE(os.stat(self.config_path).st_mode)
            self.assertEqual(mode, 0o600)


class TestBambuDryRun(unittest.TestCase):
    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.protocols.mqtt.get_status")
    def test_cmd_print_dry_run_success(self, mock_get_status, mock_get_printer):
        from bambu_cli.commands import cmd_print

        args = MagicMock()
        args.file = "test.3mf"
        args.confirm = False
        args.dry_run = True
        args.ams_mapping = None
        args.use_ams = False
        args.timelapse = False
        args.skip_bed_leveling = False
        args.skip_flow_cali = False

        mock_ftp = MagicMock()
        mock_ftp.nlst.return_value = ["test.3mf"]
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer
        mock_get_status.return_value = {"gcode_state": "IDLE"}

        # Should not raise SystemExit
        cmd_print(args)

        mock_ftp.nlst.assert_called_once_with("/model/")
        # Once to prove the connection, once for the state a real start would be refused on.
        assert mock_get_status.call_count == 2


class TestBambuSimulation(unittest.TestCase):
    def test_simulation_mode_status(self):
        from bambu_cli.commands import cmd_status

        mock_logger = MagicMock()
        args = MagicMock()
        args.json = False
        args.verbose = False
        args.sim = True

        # Enable sim mode via the runtime context for the test
        with (
            settings_ctx(simulation=True),
            patch("bambu_cli.commands.status.logger", mock_logger),
            patch("bambu_cli.protocols.mqtt_cmd.logger", mock_logger),
        ):
            cmd_status(args)
            self.assertTrue(
                any("Fetching simulated printer status" in call[0][0] for call in mock_logger.info.call_args_list)
            )
            self.assertTrue(any("State: IDLE" in call[0][0] for call in mock_logger.info.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_simulation_mode_upload(self, mock_logger):
        from bambu_cli.commands import cmd_upload

        args = MagicMock()
        args.file = "test.3mf"
        args.dry_run = False
        args.sim = True

        with settings_ctx(simulation=True):
            # Use a real file (not mock_open) so _SimFtp's fp.tell()/seek()-based
            # size bookkeeping — and upload_file's post-transfer size
            # verification against it — reflect actual byte counts.
            local_path = os.path.join(os.getcwd(), "test.3mf")
            with open(local_path, "wb") as f:
                f.write(minimal_3mf(pad=1024))
            try:
                cmd_upload(args)
            finally:
                os.unlink(local_path)

            self.assertTrue(
                any("Connecting to simulated FTPS server" in call[0][0] for call in mock_logger.info.call_args_list)
            )
            self.assertTrue(
                any("Uploaded test.3mf to printer" in call[0][0] for call in mock_logger.info.call_args_list)
            )


class TestBambuSecurity(unittest.TestCase):
    @patch("bambu_cli.download.downloader.logger")
    def test_cmd_download_path_traversal_evasion(self, mock_logger):
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "https://example.com/file.stl%00../../../../etc/passwd"
        args.output = "/tmp"
        args.name = None

        mock_resp = MagicMock()
        mock_resp.read.side_effect = [b"data", b""]
        mock_opener = MagicMock()
        mock_opener.open.return_value.__enter__.return_value = mock_resp
        with patch("builtins.open", mock_open()), patch("os.path.getsize", return_value=1024):
            cmd_download(
                args,
                opener_factory=lambda: mock_opener,
                noncolliding_path=lambda p: p,
            )

        self.assertTrue(any("/tmp/passwd.stl" in call[0][0] for call in mock_logger.info.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("json.dump")
    def test_slice_parameter_injection_safety(self, mock_json_dump, mock_logger):
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "test.stl"
        args.quality = "standard"
        args.output = "."
        args.copies = 1  # Ensure copies is an int
        # Inject malicious string into a parameter that gets dumped to JSON
        args.support_interface_pattern = 'rectilinear", "malicious": "injected'

        mock_proc = _setup_slice_proc(MagicMock())

        original_open = io.open
        original_load = json.load

        def custom_open(file, *args, **kwargs):
            if "config.json" in str(file):
                return original_open(file, *args, **kwargs)
            m = mock_open(read_data="{}")
            return m(file, *args, **kwargs)

        def custom_load(fp, *args, **kwargs):
            try:
                if hasattr(fp, "name") and "config.json" in str(fp.name):
                    return original_load(fp, *args, **kwargs)
            except Exception:
                pass
            return {}

        with (
            patch("os.path.exists", return_value=True),
            patch("os.access", return_value=True),
            patch("os.path.isdir", return_value=True),
            patch("os.listdir", return_value=["0.20mm Standard @BBL P1P.json"]),
            patch(
                "bambu_cli.slicer.cmd._resolve_filament_profile",
                return_value=("/tmp/mock_profiles/filament/Bambu PLA Basic @base.json", ["Bambu PLA Basic"]),
            ),
            patch("builtins.open", side_effect=custom_open),
            patch("json.load", side_effect=custom_load),
            patch("tempfile.NamedTemporaryFile"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("os.unlink"),
            patch("os.path.getsize", return_value=1024),
            patch("bambu_cli.slicer.output._is_valid_sliced_3mf", return_value=True),
        ):
            cmd_slice(args)

        # Verify that json.dump was called and it escaped the quotes
        process_data = mock_json_dump.call_args_list[0][0][0]
        self.assertEqual(process_data["support_interface_pattern"], 'rectilinear", "malicious": "injected')


class TestDoctorRedaction(unittest.TestCase):
    """doctor's human output must not leak the LAN IP or a pinned cert fingerprint."""

    @staticmethod
    def _logged(mock_logger):
        calls = list(mock_logger.info.call_args_list) + list(mock_logger.warning.call_args_list)
        return [c[0][0] for c in calls if c[0]]

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_human_output_redacts_printer_ip_by_default(
        self, mock_logger, mock_get_ftp, mock_get_status, mock_probe, mock_get_ver
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.context import current_settings

        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        settings = current_settings()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"))
            cmd_doctor(args)

        logged = self._logged(mock_logger)
        self.assertIn(f"   [2/4] Verifying MQTT connectivity to <redacted>:{settings.mqtt_port}...", logged)
        self.assertIn("   [3/4] Verifying FTPS connectivity to <redacted>:990...", logged)
        self.assertFalse(
            [line for line in logged if settings.printer_ip in line],
            f"doctor human output leaked the printer IP {settings.printer_ip}",
        )

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_human_output_shows_printer_ip_with_verbose(
        self, mock_logger, mock_get_ftp, mock_get_status, mock_probe, mock_get_ver
    ):
        """Guard for the -v escape hatch.

        Honest note: this assertion also passes on pre-redaction main, so it is
        not a regression proof -- it exists so a future change cannot silently
        remove the way a user gets the real address back for debugging.
        """
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.context import current_settings

        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        settings = current_settings()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, verbose=True, output=os.path.join(td, "caps.json"))
            cmd_doctor(args)

        logged = self._logged(mock_logger)
        self.assertIn(f"   [2/4] Verifying MQTT connectivity to {settings.printer_ip}:{settings.mqtt_port}...", logged)
        self.assertIn(f"   [3/4] Verifying FTPS connectivity to {settings.printer_ip}:990...", logged)
        self.assertFalse([line for line in logged if "<redacted>:" in line])

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value="ab" * 32)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ab" * 32)
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_hides_fingerprint_when_already_pinned(
        self, mock_logger, mock_get_ftp, mock_get_status, mock_probe, mock_expected, mock_get_ver
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor

        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"))
            cmd_doctor(args)

        logged = self._logged(mock_logger)
        self.assertFalse(
            [line for line in logged if "ab" * 32 in line],
            "doctor printed the pinned certificate fingerprint without -v",
        )
        self.assertIn(
            "   \U0001f510 \u2705 Printer certificate matches the pinned cert_fingerprint in your config.", logged
        )

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.commands.doctor._offer_pin_fingerprint", return_value=False)
    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="cd" * 32)
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_shows_fingerprint_when_not_pinned(
        self, mock_logger, mock_get_ftp, mock_get_status, mock_probe, mock_expected, mock_offer, mock_get_ver
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor

        mock_get_status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"))
            cmd_doctor(args)

        logged = self._logged(mock_logger)
        hex_line = "   \U0001f510 Printer certificate SHA-256: " + "cd" * 32
        hint = '      Add "cert_fingerprint": "<above>" to config.json to pin this connection.'
        self.assertIn(hex_line, logged)
        self.assertIn(hint, logged)
        self.assertLess(logged.index(hex_line), logged.index(hint))


class TestDoctorEdgeCases(unittest.TestCase):
    def setUp(self):
        install_baseline_context()

    def tearDown(self):
        install_baseline_context()

    def _logged(self, mock_backend):
        out = []
        for call in mock_backend.info.call_args_list:
            out.append(str(call[0][0]))
        for call in mock_backend.warning.call_args_list:
            out.append(str(call[0][0]))
        for call in mock_backend.error.call_args_list:
            out.append(str(call[0][0]))
        return out

    def test_cmd_doctor_invalid_output_path_dash(self):
        import argparse
        from bambu_cli.commands import cmd_doctor

        args = argparse.Namespace(json=True, output="-invalid_name.json", verbose=False)
        with patch("bambu_cli.utils.emit_json") as mock_emit:
            with self.assertRaises(BambuError) as cm:
                cmd_doctor(args)
            self.assertEqual(cm.exception.exit_code, 3)
            mock_emit.assert_called_once()
            payload = mock_emit.call_args[0][0]
            self.assertEqual(payload["failed_step"], "validate")
            self.assertFalse(payload["ok"])

    def test_cmd_doctor_ensure_parent_dir_error(self):
        import argparse
        from bambu_cli.commands import cmd_doctor

        args = argparse.Namespace(json=True, output="/invalid/dir/caps.json", verbose=False)
        with patch("bambu_cli.commands.doctor._ensure_parent_dir", side_effect=BambuError("perm error", exit_code=3)):
            with patch("bambu_cli.utils.emit_json") as mock_emit:
                with self.assertRaises(BambuError) as cm:
                    cmd_doctor(args)
                self.assertEqual(cm.exception.exit_code, 3)
                mock_emit.assert_called_once()
                payload = mock_emit.call_args[0][0]
                self.assertEqual(payload["failed_step"], "validate")

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", side_effect=Exception("network down"))
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_probe_cert_fingerprint_exception(
        self, mock_logger, mock_get_ftp, mock_status, mock_probe, mock_get_ver
    ):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=False)
            cmd_doctor(args)

            self.assertTrue(os.path.exists(os.path.join(td, "caps.json")))

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value="aa" * 32)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="bb" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_fingerprint_mismatch(
        self, mock_logger, mock_get_ftp, mock_status, mock_probe, mock_expected, mock_get_ver
    ):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=False)
            cmd_doctor(args)

        logged = self._logged(mock_logger)
        self.assertTrue(any("Printer certificate does NOT match" in line for line in logged))

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value="cc" * 32)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="cc" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_verbose_pinned_fingerprint(
        self, mock_logger, mock_get_ftp, mock_status, mock_probe, mock_expected, mock_get_ver
    ):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=True)
            cmd_doctor(args)

        logged = self._logged(mock_logger)
        self.assertTrue(any("Printer certificate SHA-256: " + "cc" * 32 in line for line in logged))

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="dd" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "X1C", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    def test_cmd_doctor_camera_notes(self, mock_get_ftp, mock_status, mock_probe, mock_get_ver):
        import argparse
        import json
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()

        with settings_ctx(printer_model="X1C", camera_direct_only=True):
            with tempfile.TemporaryDirectory() as td:
                out_file = os.path.join(td, "caps1.json")
                args = argparse.Namespace(json=False, output=out_file, verbose=False)
                cmd_doctor(args)
                with open(out_file, "r") as f:
                    data = json.load(f)
                self.assertIn("camera_direct_only is set", data["capabilities"]["camera_snapshot_note"])

        with settings_ctx(printer_model="X1C", camera_direct_only=False, camera_allow_streamer=True):
            with tempfile.TemporaryDirectory() as td:
                out_file = os.path.join(td, "caps2.json")
                args = argparse.Namespace(json=False, output=out_file, verbose=False)
                cmd_doctor(args)
                with open(out_file, "r") as f:
                    data = json.load(f)
                self.assertIn("camera_allow_streamer is set", data["capabilities"]["camera_snapshot_note"])

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ee" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    def test_cmd_doctor_output_write_oserror(self, mock_get_ftp, mock_status, mock_probe, mock_get_ver):
        import argparse
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        args = argparse.Namespace(json=True, output="/tmp/test_caps.json", verbose=False)

        orig_open = open

        def custom_open(file, *args, **kwargs):
            if "test_caps.json" in str(file):
                raise OSError("Disk full")
            return orig_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=custom_open):
            with patch("bambu_cli.utils.emit_json") as mock_emit:
                with self.assertRaises(BambuError) as cm:
                    cmd_doctor(args)
                self.assertEqual(cm.exception.exit_code, 3)
                mock_emit.assert_called_once()
                payload = mock_emit.call_args[0][0]
                self.assertEqual(payload["failed_step"], "output")

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ff" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    def test_cmd_doctor_json_mode_reported_ip(self, mock_get_ftp, mock_status, mock_probe, mock_get_ver):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()

        # Non-verbose JSON mode -> IP redacted
        with settings_ctx(printer_ip="192.168.1.50"):
            with tempfile.TemporaryDirectory() as td:
                args = argparse.Namespace(json=True, output=os.path.join(td, "caps.json"), verbose=False)
                with patch("bambu_cli.utils.emit_json") as mock_emit:
                    cmd_doctor(args)
                    payload = mock_emit.call_args[0][0]
                    self.assertEqual(payload["printer_ip"], "<redacted>")

        # Verbose JSON mode -> IP exposed
        with settings_ctx(printer_ip="192.168.1.50"):
            with tempfile.TemporaryDirectory() as td:
                args = argparse.Namespace(json=True, output=os.path.join(td, "caps.json"), verbose=True)
                with patch("bambu_cli.utils.emit_json") as mock_emit:
                    cmd_doctor(args)
                    payload = mock_emit.call_args[0][0]
                    self.assertEqual(payload["printer_ip"], "192.168.1.50")

    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[])
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="11" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.00.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    def test_cmd_doctor_empty_modules(self, mock_get_ftp, mock_status, mock_probe, mock_get_ver):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=False)
            cmd_doctor(args)
            self.assertTrue(os.path.exists(os.path.join(td, "caps.json")))

    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="22" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value=None)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_mqtt_fail_with_fp_pin_hint(self, mock_logger, mock_status, mock_probe, mock_expected):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=False)
            with self.assertRaises(BambuError) as cm:
                cmd_doctor(args)
            self.assertEqual(cm.exception.exit_code, 2)

        logged = self._logged(mock_logger)
        self.assertTrue(any("The printer uses a self-signed certificate" in line for line in logged))

    def test_cmd_doctor_passes_network_timeout_to_probe_cert_fingerprint(self):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_ftp = MagicMock()
        mock_ftp.__enter__.return_value = mock_ftp
        mock_ftp.__exit__.return_value = False
        with (
            tempfile.TemporaryDirectory() as td,
            settings_ctx(cert_fingerprint=None, printer_ip="10.0.0.9"),
            patch("bambu_cli.commands.doctor.load_config"),
            patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa" * 32) as mock_probe,
            patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05"}),
            patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[]),
            patch("bambu_cli.printer.BambuPrinter.get_ftp_client", return_value=mock_ftp),
            patch("bambu_cli.commands.doctor._offer_pin_fingerprint", return_value=False),
            patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None),
        ):
            args = argparse.Namespace(
                json=False, output=os.path.join(td, "caps.json"), verbose=False, network_timeout=3.0
            )
            cmd_doctor(args, ctx=None)
        mock_probe.assert_called_once_with("10.0.0.9", 990, timeout=3.0)

    def test_cmd_doctor_capabilities_sanitizes_nan_values(self):
        import argparse
        import tempfile
        from bambu_cli.commands import cmd_doctor

        mock_ftp = MagicMock()
        mock_ftp.__enter__.return_value = mock_ftp
        mock_ftp.__exit__.return_value = False
        with (
            tempfile.TemporaryDirectory() as td,
            settings_ctx(cert_fingerprint="aa" * 32),
            patch("bambu_cli.commands.doctor.load_config"),
            patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": float("nan"), "sw_ver": "01.05"}),
            patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[]),
            patch("bambu_cli.printer.BambuPrinter.get_ftp_client", return_value=mock_ftp),
            patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None),
        ):
            out = os.path.join(td, "caps.json")
            args = argparse.Namespace(json=False, output=out, verbose=False, network_timeout=1.0)
            cmd_doctor(args, ctx=None)

            with open(out, encoding="utf-8") as fh:
                raw = fh.read()
        self.assertNotIn("NaN", raw)
        data = json.loads(raw)
        self.assertIsNone(data["model"])
        self.assertEqual(data["firmware"], "01.05")

    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None)
    @patch("bambu_cli.printer.BambuPrinter.status")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_mqtt_connection_error_emits_mqtt_failure(
        self, mock_logger, mock_status, mock_probe, mock_expected
    ):
        import argparse

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.errors import PrinterConnectionError

        mock_status.side_effect = PrinterConnectionError("broker unreachable")
        args = argparse.Namespace(json=True, output=None, verbose=False)
        with patch("bambu_cli.utils.emit_json") as mock_emit, self.assertRaises(BambuError) as cm:
            cmd_doctor(args)
        self.assertEqual(cm.exception.exit_code, 2)
        payload = mock_emit.call_args[0][0]
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["failed_step"], "mqtt")
        self.assertIn("broker unreachable", payload["error"])

    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ab" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_mqtt_tls_error_emits_fingerprint_and_pin_hint(
        self, mock_logger, mock_status, mock_probe, mock_expected
    ):
        import argparse

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.errors import TLSError

        mock_status.side_effect = TLSError("pin mismatch", transport="mqtt", reason="pin_mismatch")
        args = argparse.Namespace(json=True, output=None, verbose=False)
        with patch("bambu_cli.utils.emit_json") as mock_emit, self.assertRaises(BambuError) as cm:
            cmd_doctor(args)
        self.assertEqual(cm.exception.exit_code, 2)
        payload = mock_emit.call_args[0][0]
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["failed_step"], "mqtt")
        self.assertEqual(payload["certificate_fingerprint"], "ab" * 32)
        logged = self._logged(mock_logger)
        self.assertTrue(any("The printer uses a self-signed certificate" in line for line in logged))

    @patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa" * 32)
    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.printer.BambuPrinter.storage_layout")
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "A1", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_root_storage_layout_logs_note(
        self, mock_logger, mock_get_ftp, mock_status, mock_layout, mock_get_ver, mock_probe, _mock_slicer
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.constants import FTP_ROOT_DIR

        mock_layout.return_value = FTP_ROOT_DIR
        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=False)
            cmd_doctor(args)
        logged = self._logged(mock_logger)
        self.assertTrue(any("Root storage layout detected" in line for line in logged))

    @patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa" * 32)
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    def test_cmd_doctor_malformed_modules_entry_does_not_crash(
        self, mock_get_ftp, mock_status, mock_probe, _mock_slicer
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            out1 = os.path.join(td, "caps1.json")
            with patch("bambu_cli.printer.BambuPrinter.get_version", return_value=["not-a-dict"]):
                cmd_doctor(argparse.Namespace(json=False, output=out1, verbose=False))
            with open(out1, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["firmware"], "01.05.00.00")

            out2 = os.path.join(td, "caps2.json")
            with patch(
                "bambu_cli.printer.BambuPrinter.get_version",
                return_value=["not-a-dict", {"name": "ota", "sw_ver": "01.07.00.00"}],
            ):
                cmd_doctor(argparse.Namespace(json=False, output=out2, verbose=False))
            with open(out2, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["firmware"], "01.07.00.00")

    @patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None)
    @patch("bambu_cli.commands.doctor._expected_fingerprint", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="cd" * 32)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_doctor_detached_ctx_uses_ctx_fingerprint_and_config_path(
        self, mock_logger, mock_probe, mock_expected, _mock_slicer
    ):
        import argparse
        import tempfile
        from pathlib import Path

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.context import RuntimeContext, Settings
        from bambu_cli.errors import PrinterConnectionError

        with tempfile.TemporaryDirectory() as td:
            custom_cfg = Path(td) / "detached_config.json"

            # 1) Detached ctx with cert_fingerprint suppresses pin hint even when global _expected_fingerprint() is None.
            mock_printer_fail = MagicMock()
            mock_printer_fail.status.side_effect = PrinterConnectionError("offline")
            ctx_pinned = RuntimeContext(
                settings=Settings(printer_ip="10.0.0.5", cert_fingerprint="ab" * 32),
                config_path=custom_cfg,
                _printer=mock_printer_fail,
            )
            with patch("bambu_cli.commands.doctor.load_config"), self.assertRaises(BambuError):
                cmd_doctor(argparse.Namespace(json=False, output=None, verbose=False), ctx=ctx_pinned)
            logged = self._logged(mock_logger)
            self.assertFalse(any("The printer uses a self-signed certificate" in line for line in logged))

            # 2) Detached ctx with config_path passes that path to _offer_pin_fingerprint.
            mock_ftp = MagicMock()
            mock_ftp.__enter__.return_value = mock_ftp
            mock_ftp.__exit__.return_value = False
            mock_printer_ok = MagicMock()
            mock_printer_ok.status.return_value = {"hw_ver": "P1P", "sw_ver": "01.05.00.00"}
            mock_printer_ok.get_version.return_value = []
            mock_printer_ok.get_ftp_client.return_value = mock_ftp
            ctx_unpinned = RuntimeContext(
                settings=Settings(printer_ip="10.0.0.5", cert_fingerprint=None),
                config_path=custom_cfg,
                _printer=mock_printer_ok,
            )
            with (
                patch("bambu_cli.commands.doctor.load_config"),
                patch("bambu_cli.commands.doctor._offer_pin_fingerprint", return_value=False) as mock_offer,
            ):
                cmd_doctor(
                    argparse.Namespace(json=False, output=os.path.join(td, "caps.json"), verbose=False),
                    ctx=ctx_unpinned,
                )
            mock_offer.assert_called_once_with("cd" * 32, custom_cfg, False, printer_name=None)

    @patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None)
    @patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ee" * 32)
    @patch("bambu_cli.printer.BambuPrinter.get_version", return_value=[{"name": "ota", "sw_ver": "01.05.00.00"}])
    @patch("bambu_cli.printer.BambuPrinter.status", return_value={"hw_ver": "P1P", "sw_ver": "01.05.00.00"})
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    def test_cmd_doctor_auto_temp_cap_path_cleaned_up_on_write_oserror(
        self, mock_get_ftp, mock_status, mock_get_ver, mock_probe, _mock_slicer
    ):
        import argparse
        import tempfile

        from bambu_cli.commands import cmd_doctor
        from bambu_cli.commands import doctor as doctor_mod

        mock_get_ftp.return_value.__enter__.return_value = MagicMock()
        created_paths = []
        real_mkstemp = doctor_mod.tempfile.mkstemp

        def tracking_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            created_paths.append(path)
            return fd, path

        orig_open = open

        def failing_open(file, *args, **kwargs):
            if str(file) in created_paths:
                raise OSError("disk full")
            return orig_open(file, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(json=True, output=None, verbose=False)
            with (
                patch.object(doctor_mod.tempfile, "mkstemp", side_effect=lambda **kw: tracking_mkstemp(dir=td, **kw)),
                patch("builtins.open", side_effect=failing_open),
                patch("bambu_cli.utils.emit_json") as mock_emit,
                self.assertRaises(BambuError) as cm,
            ):
                cmd_doctor(args)
            self.assertEqual(cm.exception.exit_code, 3)
            self.assertEqual(len(created_paths), 1)
            self.assertFalse(os.path.exists(created_paths[0]))
            payload = mock_emit.call_args[0][0]
            self.assertEqual(payload["failed_step"], "output")


if __name__ == "__main__":
    unittest.main()
