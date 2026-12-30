"""Print command: the physical-action path and its --confirm gate."""

from tests.bambu_test_base import *  # noqa: F401,F403
import pytest


@pytest.fixture(autouse=True)
def _idle_printer(monkeypatch):
    """These tests are about the payload; the busy check has its own (test_print_ready_check.py)."""
    monkeypatch.setattr("bambu_cli.protocols.mqtt.ensure_ready_to_print", lambda *_a, **_k: {"gcode_state": "IDLE"})


class TestBambuCmdPrint(unittest.TestCase):
    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_execute_print_command_dry_run_file_not_found(self, mock_exit, mock_logger, mock_get_status):
        from bambu_cli.protocols.mqtt import execute_print_command

        mock_ftp = MagicMock()
        mock_ftp.nlst.return_value = ["other.3mf"]
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        printer.get_ftp_client = mock_get_ftp
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})

        mock_exit.side_effect = SystemExit(3)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            execute_print_command(printer, "payload", "missing.3mf", dry_run=True)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        mock_logger.error.assert_any_call("   ❌ File missing.3mf NOT found on printer. Upload it first.")

    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_execute_print_command_dry_run_mqtt_fail(self, mock_exit, mock_logger, mock_get_status):
        from bambu_cli.protocols.mqtt import execute_print_command

        mock_ftp = MagicMock()
        mock_ftp.nlst.return_value = ["test.3mf"]
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        printer.get_ftp_client = mock_get_ftp

        mock_get_status.return_value = None

        mock_exit.side_effect = SystemExit(2)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            execute_print_command(printer, "payload", "test.3mf", dry_run=True)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_logger.error.assert_any_call("   ❌ MQTT connection failed.")

    @patch("bambu_cli.protocols.mqtt.get_status")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_execute_print_command_dry_run_exception(self, mock_exit, mock_logger, mock_get_status):
        from bambu_cli.protocols.mqtt import execute_print_command

        printer = _test_printer()
        printer.get_ftp_client = MagicMock(side_effect=OSError("FTP Error"))
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})

        mock_exit.side_effect = SystemExit(2)
        with self.assertRaises((SystemExit, BambuError)) as cm:
            execute_print_command(printer, "payload", "test.3mf", dry_run=True)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        mock_logger.error.assert_any_call("Dry run failed: FTP Error")

    @patch("bambu_cli.protocols.mqtt.create_mqtt_client")
    @patch("bambu_cli.protocols.mqtt.time.sleep")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_execute_print_command_non_sd_error(self, mock_exit, mock_logger, mock_sleep, mock_create):
        from bambu_cli.protocols.mqtt import execute_print_command

        mock_client = MagicMock()
        mock_create.return_value = mock_client

        def fake_connect(ip, port, keepalive):
            # simulate receiving message with error 1234
            msg = MagicMock()
            msg.payload = b'{"print": {"print_error": 1234}}'
            mock_client.on_message(mock_client, None, msg)

        mock_client.connect.side_effect = fake_connect

        mock_exit.side_effect = SystemExit(4)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            execute_print_command(_test_printer(), "payload", "test.3mf", dry_run=False)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 4)
        mock_logger.error.assert_called_with("Print failed with error code 1234 (hex 0x000004D2)")

    def test_generate_print_payload(self):
        from bambu_cli.job import generate_print_payload
        import json

        basename = "test_model.gcode"
        payload = generate_print_payload(basename)

        parsed = json.loads(payload)
        self.assertIn("print", parsed)
        self.assertEqual(parsed["print"]["subtask_name"], "test_model.gcode")
        self.assertEqual(parsed["print"]["url"], "file:///sdcard/model/test_model.gcode")

    @patch("bambu_cli.protocols.mqtt.create_mqtt_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("time.sleep")
    def test_execute_print_command_success(self, mock_sleep, mock_logger, mock_create_mqtt):
        from bambu_cli.protocols.mqtt import execute_print_command
        import json

        mock_client = MagicMock()
        mock_create_mqtt.return_value = mock_client

        # Simulate on_connect
        def trigger_on_connect(*args, **kwargs):
            mock_client.on_connect(mock_client, None, None, 0)
            msg = MagicMock()
            msg.payload = b'{"print": {"command": "project_file"}}'
            mock_client.on_message(mock_client, None, msg)

        mock_client.connect.side_effect = trigger_on_connect

        payload = '{"test": "payload"}'
        basename = "test_model.gcode"

        printer = _test_printer()
        execute_print_command(printer, payload, basename)

        mock_create_mqtt.assert_called_once()
        self.assertIs(mock_create_mqtt.call_args.args[0], printer)
        client_id = mock_create_mqtt.call_args.args[1]
        self.assertTrue(client_id.startswith("bambu_print-"))
        self.assertLessEqual(len(client_id), 23)
        mock_client.connect.assert_called_once()
        mock_client.loop_start.assert_called_once()
        mock_client.loop_stop.assert_called_once()
        mock_client.disconnect.assert_called_once()

        # Check success log
        self.assertTrue(any(f"🖨️  Print started: {basename}" in call[0][0] for call in mock_logger.info.call_args_list))

    @patch("bambu_cli.protocols.mqtt.create_mqtt_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("time.sleep")
    @patch("sys.exit")
    def test_execute_print_command_with_error(self, mock_exit, mock_sleep, mock_logger, mock_create_mqtt):
        from bambu_cli.protocols.mqtt import execute_print_command
        import json

        mock_client = MagicMock()
        mock_create_mqtt.return_value = mock_client
        mock_exit.side_effect = SystemExit(3)

        # Simulate receiving an error message
        def trigger_on_connect(*args, **kwargs):
            mock_client.on_connect(mock_client, None, None, 0)
            # Simulate on_message with error code
            msg = MagicMock()
            msg.payload = json.dumps({"print": {"print_error": 83935248}}).encode()
            mock_client.on_message(mock_client, None, msg)

        mock_client.connect.side_effect = trigger_on_connect

        payload = '{"test": "payload"}'
        basename = "test_model.gcode"

        with self.assertRaises((SystemExit, BambuError)):
            execute_print_command(_test_printer(), payload, basename)

        self.assertTrue(
            any("Print failed with error code 83935248" in call[0][0] for call in mock_logger.error.call_args_list)
        )
        self.assertTrue(
            any("File not found on printer SD card" in call[0][0] for call in mock_logger.info.call_args_list)
        )

    @patch("bambu_cli.protocols.mqtt.create_mqtt_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    @patch("time.sleep")
    def test_execute_print_command_exception(self, mock_sleep, mock_exit, mock_logger, mock_create_mqtt):
        from bambu_cli.protocols.mqtt import execute_print_command
        import json

        mock_client = MagicMock()
        mock_create_mqtt.return_value = mock_client
        mock_client.connect.side_effect = OSError("Connection refused")
        mock_exit.side_effect = SystemExit(2)

        payload = '{"test": "payload"}'
        basename = "test_model.gcode"

        with self.assertRaises((SystemExit, BambuError)):
            execute_print_command(_test_printer(), payload, basename)

        self.assertTrue(any("Error: Connection refused" in call[0][0] for call in mock_logger.error.call_args_list))

    @patch("bambu_cli.job.generate_print_payload")
    @patch("bambu_cli.protocols.mqtt.execute_print_command")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_print_no_confirm(self, mock_logger, mock_execute, mock_generate):
        from bambu_cli.commands import cmd_print

        args = MagicMock()
        args.confirm = False
        args.file = "test.gcode"
        args.dry_run = False
        args.ams_mapping = None
        args.use_ams = False

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_print(args)
        self.assertEqual(cm.exception.exit_code, 5)

        mock_generate.assert_not_called()
        mock_execute.assert_not_called()

        self.assertTrue(
            any(
                "⚠️  This will START a print. Add --confirm to proceed." in call[0][0]
                for call in mock_logger.warning.call_args_list
            )
        )

    @patch("bambu_cli.printer.BambuPrinter.storage_layout", return_value="/model/")
    @patch("bambu_cli.commands.print_cmd.generate_print_payload")
    @patch("bambu_cli.protocols.mqtt.execute_print_command")
    def test_cmd_print_with_confirm(self, mock_execute, mock_generate, mock_layout):
        from bambu_cli.commands import cmd_print
        from bambu_cli.printer_models import get_model

        args = MagicMock()
        args.confirm = True
        args.file = "test.gcode"
        args.dry_run = False
        args.ams_mapping = None
        args.use_ams = False
        args.timelapse = False
        args.skip_bed_leveling = True
        args.skip_flow_cali = True

        mock_generate.return_value = "test_payload"

        cmd_print(args)

        mock_generate.assert_called_once_with(
            "test.gcode",
            use_ams=False,
            ams_mapping=None,
            timelapse=False,
            bed_leveling=False,
            flow_cali=False,
            plate=1,
            model=get_model("P1P"),
            url="file:///sdcard/model/test.gcode",
        )
        from bambu_cli.constants import COMMAND_TIMEOUT

        mock_execute.assert_called_once_with(
            ANY,
            "test_payload",
            "test.gcode",
            dry_run=False,
            command_timeout=float(COMMAND_TIMEOUT),
            baseline_error=None,
        )


class TestCmdPrintLocalPathHint(unittest.TestCase):
    """`plate print <local path>` must explain what `print` takes, not blame the name."""

    def _run(self, file_arg):
        import argparse

        from bambu_cli.commands.print_cmd import cmd_print

        args = argparse.Namespace(file=file_arg, confirm=False, dry_run=False, json=False)
        with self.assertRaises(BambuError) as cm:
            cmd_print(args, ctx=MagicMock())
        return cm.exception

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_model_path_points_at_job(self, _logger):
        exc = self._run("tests/fixtures/cube.stl")
        self.assertEqual(exc.exit_code, 3)
        self.assertEqual(exc.failed_step, "validate")
        self.assertIn("looks like a local path", str(exc))
        self.assertIn("already on the printer", str(exc))
        self.assertNotIn("unsafe name", str(exc))
        self.assertEqual(exc.next_command, ["job", "tests/fixtures/cube.stl", "--confirm"])

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_sliced_path_points_at_upload(self, _logger):
        exc = self._run("out/cube.gcode.3mf")
        self.assertEqual(exc.exit_code, 3)
        self.assertEqual(exc.next_command, ["upload", "out/cube.gcode.3mf"])
        self.assertIn("plate print <name> --confirm", str(exc))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_windows_separator_counts_as_path(self, _logger):
        exc = self._run("models\\cube.stl")
        self.assertIn("looks like a local path", str(exc))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_plain_unsafe_name_keeps_old_message(self, _logger):
        exc = self._run("bad:name.3mf")
        self.assertEqual(exc.exit_code, 3)
        self.assertIn("unsafe name", str(exc))
        self.assertIsNone(exc.next_command)


class TestPrintStructuredErrors(unittest.TestCase):
    """Structured BambuError metadata and --json envelopes for execute_print_command."""

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_dry_run_file_not_found_structured_error(self, mock_logger):
        from bambu_cli.constants import EXIT_FILE_ERROR
        from bambu_cli.protocols.mqtt import execute_print_command

        mock_ftp = MagicMock()
        mock_ftp.nlst.return_value = ["other.3mf"]
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        printer.get_ftp_client = mock_get_ftp
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})

        with self.assertRaises(BambuError) as cm:
            execute_print_command(printer, "payload", "missing.3mf", dry_run=True)

        exc = cm.exception
        self.assertEqual(exc.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(str(exc), "File missing.3mf was not found on printer. Upload it first.")
        self.assertEqual(exc.failed_step, "dry_run")
        self.assertEqual(exc.extra, {"file": "missing.3mf", "printed": False})
        self.assertTrue(exc.logged)
        mock_logger.error.assert_called_once_with("   ❌ File missing.3mf NOT found on printer. Upload it first.")

    @patch("bambu_cli.protocols.mqtt.get_status", return_value=None)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_dry_run_mqtt_fail_structured_error(self, mock_logger, _mock_status):
        from bambu_cli.constants import EXIT_NETWORK_ERROR
        from bambu_cli.protocols.mqtt import execute_print_command

        mock_ftp = MagicMock()
        mock_ftp.nlst.return_value = ["test.3mf"]
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        printer.get_ftp_client = mock_get_ftp

        with self.assertRaises(BambuError) as cm:
            execute_print_command(printer, "payload", "test.3mf", dry_run=True)

        exc = cm.exception
        self.assertEqual(exc.exit_code, EXIT_NETWORK_ERROR)
        self.assertEqual(str(exc), "MQTT connection failed.")
        self.assertEqual(exc.failed_step, "dry_run")
        self.assertEqual(exc.extra, {"file": "test.3mf", "printed": False})
        self.assertTrue(exc.logged)
        mock_logger.error.assert_called_once_with("   ❌ MQTT connection failed.")

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_dry_run_exception_structured_error(self, mock_logger):
        from bambu_cli.constants import EXIT_NETWORK_ERROR
        from bambu_cli.protocols.mqtt import execute_print_command

        printer = _test_printer()
        printer.get_ftp_client = MagicMock(side_effect=OSError("FTP Error"))
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})

        with self.assertRaises(BambuError) as cm:
            execute_print_command(printer, "payload", "test.3mf", dry_run=True)

        exc = cm.exception
        self.assertEqual(exc.exit_code, EXIT_NETWORK_ERROR)
        self.assertEqual(str(exc), "Dry run failed: FTP Error")
        self.assertEqual(exc.failed_step, "dry_run")
        self.assertEqual(exc.extra, {"file": "test.3mf", "printed": False})
        self.assertTrue(exc.logged)
        mock_logger.error.assert_called_once_with("Dry run failed: FTP Error")

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_simulation_file_not_found_structured_error(self, mock_logger):
        from bambu_cli.constants import EXIT_FILE_ERROR
        from bambu_cli.protocols.mqtt import execute_print_command

        printer = _test_printer(simulation_mode=True)
        with self.assertRaises(BambuError) as cm:
            execute_print_command(printer, "payload", "missing.3mf", dry_run=False)

        exc = cm.exception
        self.assertEqual(exc.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(str(exc), "File missing.3mf not found on simulated printer. Upload it first.")
        self.assertEqual(exc.failed_step, "print")
        self.assertEqual(exc.extra, {"file": "missing.3mf", "printed": False})
        self.assertTrue(exc.logged)
        mock_logger.error.assert_called_once_with("File missing.3mf not found on simulated printer. Upload it first.")

    def test_cli_sim_print_missing_json_envelope_and_single_stderr_log(self):
        import json
        import subprocess
        import sys
        from pathlib import Path

        script = Path(__file__).resolve().parent.parent / "scripts" / "bambu.py"
        proc = subprocess.run(
            [sys.executable, str(script), "--sim", "print", "missing.3mf", "--confirm", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(proc.returncode, 3)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["command"], "print")
        self.assertEqual(payload["exit_code"], 3)
        self.assertEqual(payload["error"], "File missing.3mf not found on simulated printer. Upload it first.")
        self.assertEqual(payload["failed_step"], "print")
        self.assertEqual(payload["file"], "missing.3mf")
        self.assertIs(payload["printed"], False)
        self.assertEqual(proc.stderr.count("not found on simulated printer"), 1)

    def test_cli_print_dry_run_json_envelope_and_no_duplicate_log(self):
        import io
        import json
        import sys
        from contextlib import redirect_stdout

        from bambu_cli import cli as cli_mod
        from bambu_cli import context as context_mod
        from bambu_cli import utils as utils_mod

        printer = _test_printer()
        mock_ftp = MagicMock()
        mock_ftp.nlst.return_value = []
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer.get_ftp_client = mock_get_ftp
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})

        prev_ctx = context_mod.get_current()
        ctx = context_mod.RuntimeContext(
            settings=context_mod.Settings(
                printer_ip="192.168.1.50",
                serial="01P00A000000000",
                printer_model="P1P",
            )
        )
        ctx.printer = lambda: printer
        stdout = io.StringIO()
        utils_mod._JSON_EMITTED = False
        try:
            with (
                patch.object(sys, "argv", ["plate", "print", "missing.3mf", "--dry-run", "--json"]),
                patch("bambu_cli.config.load_config", side_effect=lambda **_k: context_mod.set_current(ctx)),
                patch("bambu_cli.cli.setup_logging"),
                patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
                redirect_stdout(stdout),
                self.assertRaises(SystemExit) as cm,
            ):
                cli_mod.main()
        finally:
            context_mod.set_current(prev_ctx)

        self.assertEqual(cm.exception.code, 3)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["command"], "print")
        self.assertEqual(payload["exit_code"], 3)
        self.assertEqual(payload["error"], "File missing.3mf was not found on printer. Upload it first.")
        self.assertEqual(payload["failed_step"], "dry_run")
        self.assertEqual(payload["file"], "missing.3mf")
        self.assertIs(payload["printed"], False)
        mock_logger.error.assert_called_once_with("   ❌ File missing.3mf NOT found on printer. Upload it first.")

    def test_job_json_print_step_failure_includes_printer_error_codes(self):
        import argparse
        import io
        import json
        import tempfile
        import zipfile
        from contextlib import redirect_stdout
        from pathlib import Path

        from bambu_cli import utils as utils_mod
        from tests.bambu_test_base import model_context
        from bambu_cli.job import JobSteps, _run_job
        from bambu_cli.protocols import mqtt as mqtt_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            model = Path(tmpdir) / "cube.gcode.3mf"
            with zipfile.ZipFile(model, "w") as zf:
                zf.writestr("Metadata/plate_1.gcode", "G28\n")

            printer = _test_printer(simulation_mode=False)
            client = MagicMock()

            def connect(*_a, **_k):
                client.on_connect(client, None, None, 0)

            def loop_start():
                msg = MagicMock()
                msg.payload = json.dumps({"print": {"command": "project_file", "print_error": 83935248}}).encode()
                client.on_message(client, None, msg)

            client.connect.side_effect = connect
            client.loop_start.side_effect = loop_start

            def fail_print(print_args):
                with (
                    patch.object(mqtt_mod, "create_mqtt_client", return_value=client),
                    patch.object(mqtt_mod, "_mqtt_connect"),
                ):
                    mqtt_mod.execute_print_command(printer, "{}", print_args.file, dry_run=False, command_timeout=1)

            args = argparse.Namespace(
                source=str(model),
                confirm=True,
                upload_only=False,
                dry_run=False,
                json=True,
                keep_local=True,
                no_slice=True,
                plate=None,
                use_ams=False,
                ams_mapping=None,
                timelapse=False,
                skip_bed_leveling=False,
                skip_flow_cali=False,
                output_dir=tmpdir,
                max_download_mb=None,
            )
            steps = JobSteps(upload=lambda _upload_args: "cube.gcode.3mf", print_=fail_print)
            ctx = model_context()
            stdout = io.StringIO()
            utils_mod._JSON_EMITTED = False
            with (
                patch("bambu_cli.logging_utils._BACKEND"),
                redirect_stdout(stdout),
                self.assertRaises(BambuError) as cm,
            ):
                _run_job(ctx, args, steps)

        self.assertEqual(cm.exception.exit_code, 3)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["command"], "job")
        self.assertEqual(payload["exit_code"], 3)
        self.assertEqual(payload["failed_step"], "print")
        self.assertEqual(payload["error"], "File not found on printer SD card. Check filename with 'files' command.")
        self.assertEqual(
            payload["print_error"]["error"],
            "File not found on printer SD card. Check filename with 'files' command.",
        )
        self.assertEqual(payload["print_error"]["file"], "cube.gcode.3mf")
        self.assertIs(payload["print_error"]["printed"], False)
        self.assertEqual(payload["print_error"]["printer_error_code"], 83935248)
        self.assertEqual(payload["print_error"]["printer_error_code_hex"], "0x0500C010")


def test_cmd_print_ams_mapping_labels_and_indexes_produce_identical_payload():
    import json

    from bambu_cli.cliparse import build_parser
    from bambu_cli.commands.print_cmd import cmd_print
    from bambu_cli.job.payload import generate_print_payload

    for mapping_arg in ("A1,B2", "0,5"):
        sent = []

        class _FakePrinter:
            def print_url(self, basename, timeout=None, model=None):
                return f"file:///sdcard/model/{basename}"

        args = build_parser().parse_args(["print", "model.3mf", "--use-ams", "--ams-mapping", mapping_arg, "--confirm"])
        ctx = MagicMock(printer=lambda: _FakePrinter())
        ctx.settings.printer_model = "P1S"
        with (
            patch("bambu_cli.commands.print_cmd.generate_print_payload", generate_print_payload),
            patch(
                "bambu_cli.protocols.mqtt.execute_print_command",
                side_effect=lambda _printer, payload, _basename, **_kw: sent.append(json.loads(payload)),
            ),
        ):
            cmd_print(args, ctx=ctx)

        assert len(sent) == 1
        assert sent[0]["print"]["use_ams"] is True
        assert sent[0]["print"]["ams_mapping"] == [0, 5]


def test_cmd_print_bool_plate_falls_back_to_plate_one():
    import argparse
    import json

    from bambu_cli.commands.print_cmd import cmd_print
    from bambu_cli.job.payload import generate_print_payload

    sent = []

    class _FakePrinter:
        def print_url(self, basename, timeout=None, model=None):
            return f"file:///sdcard/model/{basename}"

    args = argparse.Namespace(
        file="model.3mf",
        confirm=True,
        dry_run=False,
        plate=True,
        use_ams=False,
        ams_mapping=None,
        timelapse=False,
        skip_bed_leveling=False,
        skip_flow_cali=False,
        json=False,
    )
    ctx = MagicMock(printer=lambda: _FakePrinter())
    ctx.settings.printer_model = "P1S"
    with (
        patch("bambu_cli.commands.print_cmd.generate_print_payload", generate_print_payload),
        patch(
            "bambu_cli.protocols.mqtt.execute_print_command",
            side_effect=lambda _printer, payload, _basename, **_kw: sent.append(json.loads(payload)),
        ),
    ):
        cmd_print(args, ctx=ctx)

    assert len(sent) == 1
    assert sent[0]["print"]["param"] == "Metadata/plate_1.gcode"


def test_cmd_print_dry_run_forwards_network_timeout():
    import argparse

    from bambu_cli.commands.print_cmd import cmd_print

    mock_ftp = MagicMock()
    mock_ftp.nlst.return_value = ["model.gcode.3mf"]
    mock_get_ftp = MagicMock()
    mock_get_ftp.return_value.__enter__.return_value = mock_ftp

    printer = _test_printer()
    printer.get_ftp_client = mock_get_ftp
    printer.storage_layout = MagicMock(return_value="/model/")
    printer.status = MagicMock(return_value={"gcode_state": "IDLE"})

    args = argparse.Namespace(
        file="model.gcode.3mf",
        confirm=False,
        dry_run=True,
        plate=None,
        use_ams=False,
        ams_mapping=None,
        timelapse=False,
        skip_bed_leveling=False,
        skip_flow_cali=False,
        json=False,
        network_timeout=2.5,
    )
    ctx = MagicMock(printer=lambda: printer)
    ctx.settings.printer_model = "P1S"

    with patch("bambu_cli.logging_utils._BACKEND"):
        cmd_print(args, ctx=ctx)

    mock_get_ftp.assert_called_once_with(timeout=2.5)
    printer.status.assert_called_once_with(timeout=2.5, require_complete=False)


def test_cmd_print_dry_run_skips_print_url_and_payload_generation():
    import argparse

    from bambu_cli.commands.print_cmd import cmd_print

    printer = _test_printer()
    printer.print_url = MagicMock(side_effect=AssertionError("print_url should not be called on dry_run"))

    args = argparse.Namespace(
        file="model.gcode.3mf",
        confirm=False,
        dry_run=True,
        plate=None,
        use_ams=False,
        ams_mapping=None,
        timelapse=False,
        skip_bed_leveling=False,
        skip_flow_cali=False,
        json=False,
        network_timeout=2.5,
    )
    ctx = MagicMock(printer=lambda: printer)
    ctx.settings.printer_model = "P1S"

    with (
        patch(
            "bambu_cli.commands.print_cmd.generate_print_payload",
            side_effect=AssertionError("should not build payload"),
        ),
        patch("bambu_cli.protocols.mqtt.execute_print_command") as mock_execute,
    ):
        cmd_print(args, ctx=ctx)

    printer.print_url.assert_not_called()
    mock_execute.assert_called_once_with(printer, None, "model.gcode.3mf", dry_run=True, network_timeout=2.5)


def test_cmd_print_confirm_forwards_command_and_network_timeouts():
    from bambu_cli.cliparse import build_parser
    from bambu_cli.commands.print_cmd import cmd_print
    from bambu_cli.printer_models import get_model

    printer = _test_printer()
    printer.print_url = MagicMock(return_value="file:///sdcard/model/model.gcode.3mf")

    args = build_parser().parse_args(
        ["--network-timeout", "12.5", "--command-timeout", "75", "print", "model.gcode.3mf", "--confirm"]
    )
    ctx = MagicMock(printer=lambda: printer)
    ctx.settings.printer_model = "P1S"

    with (
        patch("bambu_cli.commands.print_cmd.generate_print_payload", return_value="{}"),
        patch("bambu_cli.protocols.mqtt.execute_print_command") as mock_execute,
    ):
        cmd_print(args, ctx=ctx)

    printer.print_url.assert_called_once_with("model.gcode.3mf", model=get_model("P1S"), timeout=12.5)
    mock_execute.assert_called_once_with(printer, "{}", "model.gcode.3mf", dry_run=False, command_timeout=75.0, baseline_error=None)


def test_cmd_print_confirm_uses_config_timeouts_when_cli_flags_omitted():
    from bambu_cli.cliparse import build_parser
    from bambu_cli.commands.print_cmd import cmd_print
    from bambu_cli.printer_models import get_model

    printer = _test_printer()
    printer.print_url = MagicMock(return_value="file:///sdcard/model/model.gcode.3mf")

    args = build_parser().parse_args(["print", "model.gcode.3mf", "--confirm"])
    ctx = MagicMock(printer=lambda: printer)
    ctx.settings.printer_model = "P1S"

    with (
        config_ctx(
            {
                "printer_ip": "127.0.0.1",
                "serial": "MOCK_SERIAL",
                "access_code": "MOCK_CODE",
                "network_timeout": 18,
                "command_timeout": 95,
            }
        ),
        patch("bambu_cli.commands.print_cmd.generate_print_payload", return_value="{}"),
        patch("bambu_cli.protocols.mqtt.execute_print_command") as mock_execute,
    ):
        cmd_print(args, ctx=ctx)

    printer.print_url.assert_called_once_with("model.gcode.3mf", model=get_model("P1S"), timeout=18.0)
    mock_execute.assert_called_once_with(printer, "{}", "model.gcode.3mf", dry_run=False, command_timeout=95.0, baseline_error=None)
