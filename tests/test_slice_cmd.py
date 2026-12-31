import argparse

from tests.bambu_test_base import *  # noqa: F401,F403
from bambu_cli.errors import BambuError


class TestBambuCmdSlice(unittest.TestCase):
    def setUp(self):
        self.access_patcher = patch("os.access", return_value=True)
        self.mock_access = self.access_patcher.start()

    def tearDown(self):
        self.access_patcher.stop()

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_invalid_filepath(self, mock_logger):
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "-invalid"

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_slice(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)

        mock_logger.error.assert_called_with("Invalid filepath: -invalid")

    @patch("os.path.exists")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_file_not_found(self, mock_logger, mock_exists):
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "notfound.stl"
        mock_exists.return_value = False

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_slice(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)

        mock_logger.error.assert_called_with("File not found: notfound.stl")

    @patch("os.path.exists")
    @patch("subprocess.run")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_step_conversion_fail(self, mock_logger, mock_subprocess_run, mock_exists):
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "test.step"

        # os.path.exists initially true for test.step, false for converted test.stl
        def exists_side_effect(path):
            if path == "test.step":
                return True
            return False

        mock_exists.side_effect = exists_side_effect

        # subprocess.run returns failure
        mock_run_result = MagicMock()
        mock_run_result.returncode = 1
        mock_subprocess_run.return_value = mock_run_result

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_slice(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        self.assertTrue(any("STEP conversion failed" in call[0][0] for call in mock_logger.error.call_args_list))

    @patch("subprocess.Popen")
    @patch("os.path.exists")
    @patch("bambu_cli.logging_utils._BACKEND")
    # The baseline test context already pins profiles_dir=/tmp/mock_profiles and
    # orca_slicer=/tmp/mock_orca (conftest resets it per test), so the
    # exists_side_effect branches below are stable across platforms.
    def test_cmd_slice_missing_machine_profile(self, mock_logger, mock_exists, mock_popen):
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "test.stl"
        args.quality = "standard"
        args.output = "."
        args.copies = 1

        mock_process = MagicMock()
        mock_process.communicate.return_value = ("", "")
        mock_process.wait.return_value = 0
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock os.path.exists to be True for the STL file, the slicer, and the process file,
        # but False for the machine profile
        def exists_side_effect(path):
            if path == "test.stl":
                return True
            if "OrcaSlicer" in path:
                return True
            if "process" in path and path.endswith(".json"):
                return True  # Assuming standard profile exists
            return False  # Machine profile or others fail

        mock_exists.side_effect = exists_side_effect

        # OrcaSlicer itself is present; only the machine profile is missing.
        with (
            patch("bambu_cli.slicer.cmd._slicer_executable_problem", return_value=None),
            self.assertRaises((SystemExit, BambuError)) as cm,
        ):
            cmd_slice(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 1)
        self.assertIn("Missing machine profile", str(cm.exception))

        # No fallback to another model's machine profile, and OrcaSlicer never runs.
        self.assertFalse(any("P1P" in call[0][0] for call in mock_logger.warning.call_args_list))
        mock_popen.assert_not_called()

    @patch("bambu_cli.slicer.output._is_valid_sliced_3mf", return_value=True)
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.path.getsize")
    @patch("os.unlink")
    @patch("subprocess.Popen")
    @patch("tempfile.NamedTemporaryFile")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("json.load")
    @patch("json.dump")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("bambu_cli.slicer.orca.platform.system", new=lambda: _HOST_SYSTEM)
    def test_cmd_slice_success(self, *mocks):
        mock_logger, mock_json_dump, mock_json_load, mock_open = mocks[:4]
        mock_tempfile, mock_subprocess_run, mock_unlink, mock_getsize = mocks[4:8]
        mock_listdir, mock_isdir, mock_exists = mocks[8:11]
        # mocks[11] is _is_valid_sliced_3mf
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "test.stl"
        args.quality = "standard"
        args.output = "."
        args.copies = 1
        args.infill = 15
        args.pattern = "3dhoneycomb"
        args.supports = False
        args.nozzle_temp = 220
        args.bed_temp = 60

        # Let's just make all exists return True and expose one filament profile
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ["Bambu PLA Basic @base.json"]

        # Mock json load
        mock_json_load.return_value = {}

        # Mock tempfile
        mock_temp = MagicMock()
        mock_temp.name = "/tmp/mock_temp.json"
        mock_tempfile.return_value = mock_temp

        # Mock subprocess Popen
        mock_process = _setup_slice_proc(MagicMock())
        mock_subprocess_run.return_value = mock_process

        # Mock getsize
        mock_getsize.return_value = 10240  # 10KB

        with patch(
            "bambu_cli.slicer.cmd._resolve_filament_profile",
            return_value=("/tmp/mock_profiles/filament/Bambu PLA Basic @base.json", ["Bambu PLA Basic"]),
        ):
            cmd_slice(args)

        # Check success message
        self.assertTrue(any("✅ Sliced: ./test_sliced.3mf" in call[0][0] for call in mock_logger.info.call_args_list))

    @patch("bambu_cli.slicer.output._is_valid_sliced_3mf", return_value=True)
    @patch("os.path.exists")
    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.path.getsize")
    @patch("os.unlink")
    @patch("subprocess.Popen")
    @patch("tempfile.NamedTemporaryFile")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("json.load")
    @patch("json.dump")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("bambu_cli.slicer.orca.platform.system", new=lambda: _HOST_SYSTEM)
    def test_cmd_slice_advanced_settings(self, *mocks):
        mock_logger, mock_json_dump, mock_json_load, mock_open = mocks[:4]
        mock_tempfile, mock_subprocess_run, mock_unlink, mock_getsize = mocks[4:8]
        mock_listdir, mock_isdir, mock_exists = mocks[8:11]
        from bambu_cli.slicer import cmd_slice

        args = MagicMock()
        args.file = "test.stl"
        args.quality = "standard"
        args.output = "."
        args.copies = 1
        args.infill = 15
        args.pattern = "3dhoneycomb"
        args.supports = True
        args.support_type = "tree"
        args.support_interface_density = 50.0
        args.support_interface_pattern = "rectilinear"
        args.walls = 4
        args.wall_type = "archaic"
        args.top_layers = 5
        args.bottom_layers = 4
        args.accel_wall = 500
        args.accel_wall_outer = 300
        args.accel_infill = 800
        args.accel_travel = 1000
        args.accel_first_layer = 200
        args.nozzle_temp = 220
        args.bed_temp = 60

        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ["Bambu PLA Basic @base.json"]
        mock_json_load.return_value = {}

        mock_temp = MagicMock()
        mock_temp.name = "/tmp/mock_temp.json"
        mock_tempfile.return_value = mock_temp

        # Mock subprocess Popen
        mock_process = _setup_slice_proc(MagicMock())
        mock_subprocess_run.return_value = mock_process
        mock_getsize.return_value = 10240

        with patch(
            "bambu_cli.slicer.cmd._resolve_filament_profile",
            return_value=("/tmp/mock_profiles/filament/Bambu PLA Basic @base.json", ["Bambu PLA Basic"]),
        ):
            cmd_slice(args)

        # Verify advanced settings were passed to json.dump
        process_data = mock_json_dump.call_args_list[0][0][0]
        self.assertEqual(process_data["support_style"], "tree")
        self.assertEqual(process_data["support_interface_density"], "50.0%")
        self.assertEqual(process_data["support_interface_pattern"], "rectilinear")
        self.assertEqual(process_data["wall_loops"], "4")
        self.assertEqual(process_data["wall_generator"], "classic")
        self.assertEqual(process_data["top_shell_layers"], "5")
        self.assertEqual(process_data["bottom_shell_layers"], "4")
        self.assertEqual(process_data["inner_wall_acceleration"], "500")
        self.assertEqual(process_data["outer_wall_acceleration"], "300")
        self.assertEqual(process_data["sparse_infill_acceleration"], "800")
        self.assertEqual(process_data["travel_acceleration"], "1000")
        self.assertEqual(process_data["initial_layer_acceleration"], "200")

        # Check success message with advanced settings
        self.assertTrue(any("✅ Sliced: ./test_sliced.3mf" in call[0][0] for call in mock_logger.info.call_args_list))


class TestConvertStepToStl(unittest.TestCase):
    @patch("bambu_cli.slicer.step_convert.subprocess.run")
    @patch("os.path.exists")
    @patch("os.path.getsize")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_convert_step_to_stl_success(self, mock_logger, mock_getsize, mock_exists, mock_run):
        from bambu_cli.slicer import _convert_step_to_stl

        mock_exists.return_value = True
        mock_getsize.return_value = 2048

        mock_conv = MagicMock()
        mock_conv.returncode = 0
        mock_run.return_value = mock_conv

        import os

        abs_step = os.path.abspath("test.step")
        abs_stl = os.path.abspath("test.stl")
        stl_path, success = _convert_step_to_stl("test.step")

        self.assertTrue(success)
        self.assertTrue(stl_path.endswith("test_.stl"))
        self.assertIn("bambu_step_", stl_path)

        self.assertEqual(mock_run.call_count, 1)
        cmd_run = mock_run.call_args[0][0]
        self.assertIn("gmsh", cmd_run)
        self.assertIn(abs_step, cmd_run)
        self.assertIn("-o", cmd_run)
        out_idx = cmd_run.index("-o") + 1
        self.assertEqual(cmd_run[out_idx], stl_path)
        mock_logger.info.assert_called_with(f"   Converted: {os.path.basename(stl_path)} (2KB)")

    @patch("bambu_cli.slicer.step_convert.subprocess.run")
    @patch("bambu_cli.slicer.step_convert.logger")
    def test_convert_step_to_stl_failure_return_code(self, mock_logger, mock_run):
        from bambu_cli.slicer import _convert_step_to_stl

        mock_conv = MagicMock()
        mock_conv.returncode = 1
        mock_run.return_value = mock_conv

        stl_path, success = _convert_step_to_stl("test.step")

        self.assertFalse(success)
        self.assertIsNone(stl_path)
        mock_logger.error.assert_called_with("STEP conversion failed.")

    @patch("bambu_cli.slicer.step_convert.subprocess.run")
    @patch("os.path.exists")
    @patch("bambu_cli.slicer.step_convert.logger")
    def test_convert_step_to_stl_failure_no_file(self, mock_logger, mock_exists, mock_run):
        from bambu_cli.slicer import _convert_step_to_stl

        mock_exists.return_value = False

        mock_conv = MagicMock()
        mock_conv.returncode = 0
        mock_run.return_value = mock_conv

        stl_path, success = _convert_step_to_stl("test.step")

        self.assertFalse(success)
        self.assertIsNone(stl_path)
        mock_logger.error.assert_called_with("STEP conversion failed.")

    @patch("bambu_cli.slicer.step_convert.subprocess.run")
    @patch("bambu_cli.slicer.step_convert.logger")
    def test_convert_step_to_stl_filenotfounderror(self, mock_logger, mock_run):
        from bambu_cli.slicer import _convert_step_to_stl

        mock_run.side_effect = FileNotFoundError()

        stl_path, success = _convert_step_to_stl("test.step")

        self.assertFalse(success)
        self.assertIsNone(stl_path)
        mock_logger.error.assert_called_with("STEP conversion failed. Please install gmsh for your platform.")

    def test_convert_step_to_stl_removes_tmpdir_with_leftover_file(self):
        """Regression: a bambu_step_* tmpdir must be fully removed even when gmsh
        leaves an extra artifact behind (which would make a bare os.rmdir fail and
        silently leak the directory)."""
        from bambu_cli.slicer import _convert_step_to_stl

        captured = {}

        def fake_run(cmd_args, **kwargs):
            out_idx = cmd_args.index("-o") + 1
            stl_path = cmd_args[out_idx]
            tmpdir = os.path.dirname(stl_path)
            captured["tmpdir"] = tmpdir
            # Simulate gmsh leaving a leftover artifact behind without producing the STL.
            with open(os.path.join(tmpdir, "gmsh-leftover.log"), "w") as fh:
                fh.write("leftover artifact")
            mock_conv = MagicMock()
            mock_conv.returncode = 1
            mock_conv.stdout = ""
            mock_conv.stderr = ""
            return mock_conv

        with patch("bambu_cli.slicer.step_convert.subprocess.run", side_effect=fake_run):
            stl_path, success = _convert_step_to_stl("test.step")

        self.assertFalse(success)
        self.assertIsNone(stl_path)
        self.assertIn("tmpdir", captured)
        self.assertFalse(
            os.path.exists(captured["tmpdir"]),
            "tmpdir with a leftover artifact must be fully removed, not just left behind",
        )


class TestBambuCmdSliceEdgeCases(unittest.TestCase):
    def setUp(self):
        self.access_patcher = patch("os.access", return_value=True)
        self.mock_access = self.access_patcher.start()

    def tearDown(self):
        self.access_patcher.stop()

    @patch("bambu_cli.slicer.cmd._convert_step_to_stl")
    @patch("os.path.exists")
    @patch("bambu_cli.slicer.step_convert.logger")
    def test_cmd_slice_step_conversion_error(self, mock_logger, mock_exists, mock_convert):
        from bambu_cli.slicer import cmd_slice

        mock_exists.return_value = True
        mock_convert.return_value = (None, False)

        args = MagicMock()
        args.file = "test.step"

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_slice(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        mock_convert.assert_called_once_with("test.step")

    @patch("bambu_cli.slicer.step_convert.subprocess.run")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_convert_step_to_stl_file_not_found(self, mock_logger, mock_run):
        from bambu_cli.slicer import _convert_step_to_stl

        mock_run.side_effect = FileNotFoundError("gmsh not found")

        filepath, success = _convert_step_to_stl("test.step")

        self.assertFalse(success)
        mock_logger.error.assert_called_with("STEP conversion failed. Please install gmsh for your platform.")

    @patch("os.path.exists")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_invalid_output_dir(self, mock_logger, mock_exists):
        from bambu_cli.slicer import cmd_slice

        mock_exists.return_value = True

        args = MagicMock()
        args.file = "test.stl"
        args.output = "-invalid_dir"

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_slice(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        mock_logger.error.assert_called_with("Invalid output directory: -invalid_dir")

    @patch("subprocess.Popen")
    @patch("bambu_cli.slicer.cmd._create_temp_machine")
    @patch("bambu_cli.slicer.cmd._create_temp_profiles")
    @patch("os.unlink")
    @patch("os.path.getsize", return_value=1024)
    @patch("os.path.exists")
    # With os.path.exists mocked True, real makedirs('/tmp/out') skips parent
    # creation and fails on Windows (WinError 3) unless the dir already exists.
    @patch("os.makedirs", MagicMock())
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("bambu_cli.slicer.output._is_valid_sliced_3mf", return_value=True)
    def test_cmd_slice_copies_logic(
        self,
        mock_valid_3mf,
        mock_logger,
        mock_exists,
        mock_getsize,
        mock_unlink,
        mock_create,
        mock_create_machine,
        mock_run,
    ):
        from bambu_cli.slicer import cmd_slice

        mock_exists.return_value = True

        mock_process = MagicMock()
        mock_process.name = "process.json"
        mock_filament = MagicMock()
        mock_filament.name = "filament.json"
        mock_create.return_value = (mock_process, mock_filament)

        mock_machine = MagicMock()
        mock_machine.name = "machine.json"
        mock_create_machine.return_value = mock_machine

        # Mock Popen
        mock_proc = _setup_slice_proc(MagicMock())
        mock_run.return_value = mock_proc

        with tempfile.TemporaryDirectory() as outdir:
            args = MagicMock()
            args.file = "test.stl"
            args.output = outdir
            args.copies = 2
            args.quality = "standard"
            args.supports = False
            args.nozzle_temp = 220
            args.bed_temp = 60
            args.infill = 15
            args.pattern = "grid"

            with (
                settings_ctx(profiles_dir="/tmp", orca_slicer="/tmp/orca"),
                patch("platform.system", return_value="Windows"),
                patch(
                    "bambu_cli.slicer.cmd._resolve_filament_profile",
                    return_value=("/tmp/filament/Bambu PLA Basic @base.json", ["Bambu PLA Basic"]),
                ),
            ):
                cmd_slice(args)

        call_args = mock_run.call_args[0][0]
        self.assertIn("--arrange", call_args)
        self.assertIn("1", call_args)

        outfile_idx = call_args.index("--export-3mf") + 1
        self.assertEqual(call_args[outfile_idx], "test_x2_sliced.3mf")

    @patch("bambu_cli.config.detect_profiles_dir", return_value="/real/OrcaSlicer/profiles/BBL")
    @patch("os.listdir", return_value=["Bambu PLA Basic @base.json"])
    @patch("os.path.isdir", return_value=True)
    @patch("os.path.exists")
    @patch("os.makedirs", MagicMock())
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_missing_profile_reports_detected_dir(
        self, mock_logger, mock_exists, mock_isdir, mock_listdir, mock_detect
    ):
        """A missing machine profile surfaces the configured + detected profiles dir."""
        from bambu_cli.slicer import cmd_slice
        import bambu_cli.utils as utils

        sep = os.sep
        # Everything resolves except the machine profile directory contents.
        mock_exists.side_effect = lambda path: f"{sep}machine{sep}" not in path

        args = MagicMock()
        args.file = "test.stl"
        args.output = "/tmp/out"
        args.copies = 1
        args.quality = "standard"
        args.filament = "PLA Basic"

        utils._LAST_ERROR_PAYLOAD = None
        with settings_ctx(profiles_dir="/tmp/mock_profiles", orca_slicer="/tmp/orca"):
            with self.assertRaises((SystemExit, BambuError)) as cm:
                cmd_slice(args)
        self.assertEqual(
            getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 1
        )  # EXIT_CONFIG_ERROR

        payload = utils._LAST_ERROR_PAYLOAD
        self.assertEqual(payload["failed_step"], "profiles")
        self.assertEqual(payload["profile"], "machine")
        self.assertEqual(payload["profiles_dir"], "/tmp/mock_profiles")
        self.assertEqual(payload["detected_profiles_dir"], "/real/OrcaSlicer/profiles/BBL")

    @patch("os.path.exists")
    @patch("os.makedirs", MagicMock())
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_slice_orca_slicer_not_found(self, mock_exit, mock_logger, mock_exists):
        from bambu_cli.slicer import cmd_slice

        def fake_exists(path):
            if "orca" in path.lower():
                return False
            return True

        mock_exists.side_effect = fake_exists

        args = MagicMock()
        args.file = "test.stl"
        args.output = "/tmp/out"
        args.copies = 1

        mock_exit.side_effect = SystemExit(1)

        with settings_ctx(orca_slicer="/tmp/missing_orca"):
            with self.assertRaises((SystemExit, BambuError)):
                cmd_slice(args)

        # The stubbed os.path.exists hides every OrcaSlicer candidate, so detection
        # finds nothing and the message appends the platform install one-liner.
        message = mock_logger.error.call_args[0][0]
        assert message.startswith("OrcaSlicer not found at /tmp/missing_orca")
        assert "then run `plate setup`" in message

    @patch("os.listdir")
    @patch("os.path.isdir")
    @patch("os.path.exists")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_discover_process_profile_branches(self, mock_logger, mock_exists, mock_isdir, mock_listdir):
        from bambu_cli.slicer import _discover_process_profile

        mock_isdir.return_value = True
        quality_map = {"standard": "0.20mm Standard @BBL P1P"}

        with settings_ctx(profiles_dir="/tmp"):
            mock_listdir.return_value = ["0.20mm Standard @BBL P1P.json"]
            result = _discover_process_profile("standard", quality_map, "P1P")
            self.assertTrue("0.20mm Standard @BBL P1P.json" in result)

            mock_listdir.return_value = ["0.20mm Extra @BBL P1P.json"]
            result = _discover_process_profile("missing", quality_map, "P1P")
            self.assertTrue("0.20mm Extra @BBL P1P.json" in result)

            # Test fallback to 0.20mm when requested layer height is not found
            mock_listdir.return_value = ["0.20mm Extra @BBL P1P.json"]
            result = _discover_process_profile("0.16mm", quality_map, "P1P")
            self.assertTrue("0.20mm Extra @BBL P1P.json" in result)
            mock_logger.warning.assert_called_with("⚠️  Requested quality not found, using: 0.20mm Extra @BBL P1P.json")

            # Test no slicer profiles found at all
            mock_listdir.return_value = []
            result = _discover_process_profile("standard", quality_map, "P1P")
            self.assertIsNone(result)
            mock_logger.error.assert_called_with(
                f"No slicer profiles for P1P found in {os.path.join('/tmp', 'process')}"
            )

            # Test directory does not exist
            mock_isdir.return_value = False
            result = _discover_process_profile("standard", quality_map, "P1P")
            self.assertIsNone(result)

    @patch("subprocess.Popen")
    @patch("bambu_cli.slicer.cmd._create_temp_machine")
    @patch("bambu_cli.slicer.cmd._create_temp_profiles")
    @patch("os.unlink")
    @patch("os.path.getsize", return_value=1024)
    @patch("os.path.exists")
    @patch("os.makedirs", MagicMock())
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_slice_error_message_parsing(
        self, mock_logger, mock_exists, mock_getsize, mock_unlink, mock_create, mock_create_machine, mock_run
    ):
        from bambu_cli.slicer import cmd_slice

        with tempfile.TemporaryDirectory() as outdir:

            def fake_exists(path):
                return path != os.path.join(outdir, "test_sliced.3mf")

            mock_exists.side_effect = fake_exists

            mock_process = MagicMock()
            mock_process.name = "process.json"
            mock_filament = MagicMock()
            mock_filament.name = "filament.json"
            mock_create.return_value = (mock_process, mock_filament)

            mock_machine = MagicMock()
            mock_machine.name = "machine.json"
            mock_create_machine.return_value = mock_machine

            # Mock Popen
            mock_proc = _setup_slice_proc(
                MagicMock(),
                returncode=1,
                stdout=b"2024-01-01 ] [error] Missing wall settings\n2024-01-01 nothing to be sliced",
            )
            mock_run.return_value = mock_proc

            args = MagicMock()
            args.file = "test.stl"
            args.output = outdir
            args.copies = 1
            args.quality = "standard"
            args.supports = False
            args.nozzle_temp = 220
            args.bed_temp = 60
            args.infill = 15
            args.pattern = "grid"

            with (
                settings_ctx(profiles_dir="/tmp", orca_slicer="/tmp/orca"),
                patch("platform.system", return_value="Windows"),
                patch(
                    "bambu_cli.slicer.cmd._resolve_filament_profile",
                    return_value=("/tmp/filament/Bambu PLA Basic @base.json", ["Bambu PLA Basic"]),
                ),
            ):
                with self.assertRaises((SystemExit, BambuError)) as cm:
                    cmd_slice(args)
                self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        mock_logger.error.assert_any_call("   Missing wall settings")
        mock_logger.error.assert_any_call("   2024-01-01 nothing to be sliced")


class TestBuildOrcaslicerCmd(unittest.TestCase):
    """Unit tests for --arrange gating: loose meshes always arrange; a
    single-copy 3MF project keeps its embedded plate placement."""

    def _build(self, copies, filepath):
        from bambu_cli.slicer.orca import _build_orcaslicer_cmd

        settings = MagicMock()
        settings.orca_slicer = "/tmp/orca"
        args = MagicMock()
        args.threads = None

        with patch("platform.system", return_value="Windows"):
            return _build_orcaslicer_cmd(
                settings,
                args,
                "machine.json",
                "process.json",
                "filament.json",
                "out.3mf",
                "/tmp/out",
                copies,
                filepath,
            )

    def test_single_copy_stl_arranges(self):
        cmd = self._build(1, "model.stl")
        self.assertIn("--arrange", cmd)

    def test_single_copy_3mf_does_not_arrange(self):
        cmd = self._build(1, "project.3mf")
        self.assertNotIn("--arrange", cmd)

    def test_multi_copy_3mf_arranges(self):
        cmd = self._build(2, "project.3mf")
        self.assertIn("--arrange", cmd)


class TestCreateTempMachine(unittest.TestCase):
    """Unit tests for _create_temp_machine's inherits-chain flattening."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.machine_dir = os.path.join(self.tmpdir.name, "machine")
        os.makedirs(self.machine_dir)
        self._produced = []

    def tearDown(self):
        for path in self._produced:
            try:
                os.unlink(path)
            except OSError:
                pass
        self.tmpdir.cleanup()

    def _write(self, name, data):
        path = os.path.join(self.machine_dir, f"{name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_inherits_chain_flattened_child_wins(self):
        from bambu_cli.slicer.profiles import _create_temp_machine

        self._write("grandparent", {"a": "g", "b": "g"})
        self._write("parent", {"inherits": "grandparent", "b": "p", "c": "p"})
        child_path = self._write("child", {"inherits": "parent", "c": "c", "d": "c"})

        tmp_machine = _create_temp_machine(child_path, profiles_dir=self.tmpdir.name)
        self._produced.append(tmp_machine.name)

        with open(tmp_machine.name, encoding="utf-8") as f:
            resolved = json.load(f)

        self.assertEqual(resolved["a"], "g")
        self.assertEqual(resolved["b"], "p")
        self.assertEqual(resolved["c"], "c")
        self.assertEqual(resolved["d"], "c")
        self.assertNotIn("inherits", resolved)

    def test_missing_parent_keeps_inherits_reference(self):
        from bambu_cli.slicer.profiles import _create_temp_machine

        child_path = self._write("child", {"inherits": "nonexistent", "d": "c"})

        tmp_machine = _create_temp_machine(child_path, profiles_dir=self.tmpdir.name)
        self._produced.append(tmp_machine.name)

        with open(tmp_machine.name, encoding="utf-8") as f:
            resolved = json.load(f)

        self.assertEqual(resolved["inherits"], "nonexistent")

    def test_corrupt_json_raises(self):
        from bambu_cli.slicer.profiles import _create_temp_machine

        child_path = os.path.join(self.machine_dir, "child.json")
        with open(child_path, "w", encoding="utf-8") as f:
            f.write("{not valid json")

        with self.assertRaises((json.JSONDecodeError, ValueError)):
            _create_temp_machine(child_path, profiles_dir=self.tmpdir.name)


class TestListSettingsStreams(unittest.TestCase):
    """`slice --list-settings` is a discovery *query*, so its listing belongs on
    stdout where it can be piped and grepped.

    Regression: every setting was emitted via ``logger.info``, which writes to
    stderr, so the obvious usage --

        plate slice --list-settings | grep layer_height

    -- silently matched nothing. Rich also wrapped long values (the ``description``
    key) across lines, breaking grep even when stderr was captured.
    """

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = self.tmpdir.name
        os.makedirs(os.path.join(root, "process"))
        os.makedirs(os.path.join(root, "filament"))
        with open(os.path.join(root, "process", "std.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "std", "layer_height": "0.2", "long_value": "a " * 80}, f)
        with open(os.path.join(root, "filament", "pla.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "pla", "flow_ratio": "1.0"}, f)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run(self):
        import io
        from contextlib import redirect_stdout

        from bambu_cli.slicer.cmd import _list_settings

        args = MagicMock()
        args.json = False
        args.list_settings = True
        settings = MagicMock()
        settings.profiles_dir = self.tmpdir.name
        buf = io.StringIO()
        with patch("bambu_cli.logging_utils._BACKEND") as mock_logger, redirect_stdout(buf):
            _list_settings(args, settings)
        return buf.getvalue(), mock_logger

    def test_settings_go_to_stdout(self):
        out, _ = self._run()
        self.assertIn("[process] layer_height = 0.2", out)
        self.assertIn("[filament] flow_ratio = 1.0", out)

    def test_settings_are_not_logged_to_stderr(self):
        """The listing must not ALSO go through the logger, or a piped stdout and a
        captured stderr would disagree about what the settings are."""
        _, mock_logger = self._run()
        logged = " ".join(str(c) for c in mock_logger.info.call_args_list)
        self.assertNotIn("[process] layer_height", logged)
        self.assertNotIn("[filament] flow_ratio", logged)

    def test_each_setting_is_one_unwrapped_line(self):
        """A long value must stay on a single line so `grep` returns it whole."""
        out, _ = self._run()
        matches = [line for line in out.splitlines() if line.startswith("[process] long_value")]
        self.assertEqual(len(matches), 1, f"expected exactly one long_value line, got {matches}")
        self.assertIn("a a a", matches[0])

    def test_header_and_hint_stay_on_stderr(self):
        """Chrome stays off stdout so a redirect captures pure data."""
        out, mock_logger = self._run()
        self.assertNotIn("Settable OrcaSlicer settings", out)
        self.assertNotIn("Override any of these", out)
        logged = " ".join(str(c) for c in mock_logger.info.call_args_list)
        self.assertIn("Settable OrcaSlicer settings", logged)

    def test_list_settings_warns_when_profiles_empty(self):
        import io
        from contextlib import redirect_stdout

        from bambu_cli.slicer.cmd import cmd_slice

        with tempfile.TemporaryDirectory() as empty_dir:
            args = argparse.Namespace(list_settings=True, json=False)
            buf = io.StringIO()
            with (
                settings_ctx(profiles_dir=empty_dir),
                patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
                redirect_stdout(buf),
            ):
                result = cmd_slice(args)
        self.assertEqual(result, empty_dir)
        warned = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        self.assertIn("No OrcaSlicer profiles found", warned)


class TestResolveFilamentProfile(unittest.TestCase):
    """Loose 2.5.x subfolder scanning and @BBL <model> vs @base preference."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.fil_dir = os.path.join(self.tmpdir.name, "filament")
        os.makedirs(os.path.join(self.fil_dir, "P1P"))
        os.makedirs(os.path.join(self.fil_dir, ".hidden"))
        self.base_path = os.path.join(self.fil_dir, "Bambu PLA Basic @base.json")
        self.p1p_path = os.path.join(self.fil_dir, "P1P", "Bambu PLA Basic @BBL P1P.json")
        for path in (self.base_path, self.p1p_path, os.path.join(self.fil_dir, ".hidden", "Ignored @base.json")):
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({}, fh)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_scans_model_subfolders_and_prefers_model_preset(self):
        from bambu_cli.slicer.cmd import _resolve_filament_profile

        matched, available = _resolve_filament_profile(self.fil_dir, "PLA Basic", model_code="P1P")
        self.assertEqual(matched, self.p1p_path)
        self.assertIn("Bambu PLA Basic @BBL P1P", available)
        self.assertNotIn("Ignored", available)

    def test_preserves_explicit_base_and_falls_back_without_model_code(self):
        from bambu_cli.slicer.cmd import _resolve_filament_profile

        explicit_match, _ = _resolve_filament_profile(self.fil_dir, "Bambu PLA Basic @base", model_code="P1P")
        self.assertEqual(explicit_match, self.base_path)

        default_match, _ = _resolve_filament_profile(self.fil_dir, "PLA Basic")
        self.assertEqual(default_match, self.base_path)

    def test_exact_base_match_beats_longer_substring_model_match(self):
        from bambu_cli.slicer.cmd import _resolve_filament_profile

        exact_base = os.path.join(self.fil_dir, "Generic PLA @base.json")
        longer_model = os.path.join(self.fil_dir, "P1P", "Generic PLA Silk @BBL P1P.json")
        for path in (exact_base, longer_model):
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({}, fh)

        matched, _ = _resolve_filament_profile(self.fil_dir, "Generic PLA", model_code="P1P")
        self.assertEqual(matched, exact_base)

    def test_nozzle_and_compatible_printers_selection(self):
        from bambu_cli.slicer.cmd import _resolve_filament_profile

        p1p_04 = self.p1p_path
        p1p_02 = os.path.join(self.fil_dir, "P1P", "Bambu PLA Basic @BBL P1P 0.2 nozzle.json")
        x1c_04 = os.path.join(self.fil_dir, "Bambu PLA Basic @BBL X1C.json")
        with open(p1p_04, "w", encoding="utf-8") as fh:
            json.dump({"compatible_printers": ["Bambu Lab P1P 0.4 nozzle"]}, fh)
        with open(p1p_02, "w", encoding="utf-8") as fh:
            json.dump({"compatible_printers": ["Bambu Lab P1P 0.2 nozzle"]}, fh)
        with open(x1c_04, "w", encoding="utf-8") as fh:
            json.dump({"compatible_printers": ["Bambu Lab X1 Carbon 0.4 nozzle", "Bambu Lab P1S 0.4 nozzle"]}, fh)

        # P1P 0.2 nozzle picks @BBL P1P 0.2 nozzle.json over @BBL P1P.json
        matched_02, _ = _resolve_filament_profile(
            self.fil_dir, "PLA Basic", model_code="P1P", compatible_printer="Bambu Lab P1P 0.2 nozzle"
        )
        self.assertEqual(matched_02, p1p_02)

        # P1S 0.4 nozzle picks @BBL X1C.json via compatible_printers over @base.json
        matched_p1s, _ = _resolve_filament_profile(
            self.fil_dir, "PLA Basic", model_code="P1S", compatible_printer="Bambu Lab P1S 0.4 nozzle"
        )
        self.assertEqual(matched_p1s, x1c_04)

        # Explicit @BBL P1P tag still overrides compatible_printer ranking
        explicit, _ = _resolve_filament_profile(
            self.fil_dir,
            "Bambu PLA Basic @BBL P1P",
            model_code="P1P",
            compatible_printer="Bambu Lab P1P 0.2 nozzle",
        )
        self.assertEqual(explicit, p1p_04)

    def test_unreadable_filament_dir_and_subdir_oserror_tolerated(self):
        from bambu_cli.slicer.cmd import _resolve_filament_profile

        real_listdir = os.listdir

        def fail_top(path):
            if path == self.fil_dir:
                raise PermissionError("denied")
            return real_listdir(path)

        with patch("os.listdir", side_effect=fail_top):
            matched, available = _resolve_filament_profile(self.fil_dir, "PLA Basic", model_code="P1P")
        self.assertIsNone(matched)
        self.assertEqual(available, [])

        p1p_subdir = os.path.join(self.fil_dir, "P1P")

        def fail_subdir(path):
            if path == p1p_subdir:
                raise PermissionError("subdir denied")
            return real_listdir(path)

        with patch("os.listdir", side_effect=fail_subdir):
            matched, available = _resolve_filament_profile(self.fil_dir, "PLA Basic", model_code="P1P")
        self.assertEqual(matched, self.base_path)
        self.assertEqual(available, ["Bambu PLA Basic"])

    def test_ignores_non_json_and_nested_dirs_in_model_subfolder(self):
        from bambu_cli.slicer.cmd import _resolve_filament_profile

        with open(os.path.join(self.fil_dir, "P1P", "README.txt"), "w", encoding="utf-8") as fh:
            fh.write("notes\n")
        os.makedirs(os.path.join(self.fil_dir, "P1P", "nested.json"), exist_ok=True)

        matched, available = _resolve_filament_profile(self.fil_dir, "PLA Basic", model_code="P1P")
        self.assertEqual(matched, self.p1p_path)
        self.assertNotIn("README.txt", available)
        self.assertNotIn("nested", available)


class TestCmdSliceEdgeHardening(unittest.TestCase):
    """Targeted tests for STEP error paths, output replace errors, inputs, and summary."""

    def _make_profiles(self, root: str) -> str:
        profiles = os.path.join(root, "profiles")
        for sub in ("machine", "process", "filament"):
            os.makedirs(os.path.join(profiles, sub), exist_ok=True)
        with open(os.path.join(profiles, "machine", "Bambu Lab P1P 0.4 nozzle.json"), "w", encoding="utf-8") as fh:
            json.dump({"nozzle_diameter": ["0.4"]}, fh)
        with open(os.path.join(profiles, "process", "0.20mm Standard @BBL P1P.json"), "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        with open(os.path.join(profiles, "filament", "Bambu PLA Basic @base.json"), "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        return profiles

    def _make_orca(self, root: str) -> str:
        orca = os.path.join(root, "orca-slicer")
        with open(orca, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(orca, 0o755)
        return orca

    def test_step_errors_report_original_step_path_not_temp_stl(self):
        import subprocess

        import bambu_cli.utils as utils
        from bambu_cli.slicer import cmd_slice

        with tempfile.TemporaryDirectory() as root:
            step_path = os.path.join(root, "bracket.step")
            with open(step_path, "w", encoding="utf-8") as fh:
                fh.write("ISO-10303-21;\n")
            step_tmp_dir = os.path.join(root, "bambu_step_xyz")
            os.makedirs(step_tmp_dir)
            temp_stl = os.path.join(step_tmp_dir, "bracket_.stl")
            with open(temp_stl, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")

            profiles = self._make_profiles(root)
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)

            # 1. Invalid quality after STEP conversion
            args = argparse.Namespace(file=step_path, output=outdir, quality="bogus", json=True, copies=1)
            utils._LAST_ERROR_PAYLOAD = None
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._convert_step_to_stl", return_value=(temp_stl, True)),
                self.assertRaises(BambuError) as cm,
            ):
                cmd_slice(args)
            self.assertEqual(cm.exception.extra["file"], step_path)
            self.assertEqual(utils._LAST_ERROR_PAYLOAD["file"], step_path)
            self.assertFalse(os.path.exists(step_tmp_dir))

            # Recreate temp_stl for the next post-conversion failures
            os.makedirs(step_tmp_dir)
            with open(temp_stl, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")

            # 2. Invalid output dir after STEP conversion
            args_bad_out = argparse.Namespace(file=step_path, output="-bad", quality="standard", json=True, copies=1)
            utils._LAST_ERROR_PAYLOAD = None
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._convert_step_to_stl", return_value=(temp_stl, True)),
                self.assertRaises(BambuError) as cm_out,
            ):
                cmd_slice(args_bad_out)
            self.assertEqual(cm_out.exception.extra["file"], step_path)

            # 3. Missing filament profile after STEP conversion
            os.makedirs(step_tmp_dir)
            with open(temp_stl, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            args_bad_fil = argparse.Namespace(
                file=step_path, output=outdir, quality="standard", filament="DoesNotExist", json=True, copies=1
            )
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._convert_step_to_stl", return_value=(temp_stl, True)),
                self.assertRaises(BambuError) as cm_fil,
            ):
                cmd_slice(args_bad_fil)
            self.assertEqual(cm_fil.exception.extra["file"], step_path)

            # 4. OrcaSlicer TimeoutExpired and OSError after STEP conversion
            for exc_to_raise in (subprocess.TimeoutExpired(["orca"], 5), OSError("exec error")):
                os.makedirs(step_tmp_dir, exist_ok=True)
                with open(temp_stl, "w", encoding="utf-8") as fh:
                    fh.write("solid s\nendsolid s\n")
                args_run = argparse.Namespace(file=step_path, output=outdir, quality="standard", json=True, copies=1)
                with (
                    settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                    patch("bambu_cli.slicer.cmd._convert_step_to_stl", return_value=(temp_stl, True)),
                    patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=exc_to_raise),
                    self.assertRaises(BambuError) as cm_run,
                ):
                    cmd_slice(args_run)
                self.assertEqual(cm_run.exception.extra["file"], step_path)

    def test_os_replace_and_output_ops_oserror_converted_to_file_error(self):
        import subprocess
        import zipfile

        from bambu_cli.constants import EXIT_FILE_ERROR
        from bambu_cli.errors import FileError
        from bambu_cli.slicer import cmd_slice

        with tempfile.TemporaryDirectory() as root:
            stl_path = os.path.join(root, "part.stl")
            with open(stl_path, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            profiles = self._make_profiles(root)
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)
            outpath = os.path.join(outdir, "part_sliced.3mf")

            def _write_produced(cmd, *_a, **_k):
                work_dir = cmd[cmd.index("--outputdir") + 1]
                out_name = cmd[cmd.index("--export-3mf") + 1]
                with zipfile.ZipFile(os.path.join(work_dir, out_name), "w") as zf:
                    zf.writestr("[Content_Types].xml", "<Types/>")
                    zf.writestr("Metadata/plate_1.gcode", "; gcode\n")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            # 1. os.replace PermissionError when outpath does not exist yet
            args = argparse.Namespace(file=stl_path, output=outdir, quality="standard", json=True, copies=1)
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_produced),
                patch("os.replace", side_effect=PermissionError("locked by viewer")),
                self.assertRaises(FileError) as cm,
            ):
                cmd_slice(args)
            self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
            self.assertEqual(cm.exception.failed_step, "slicer")
            self.assertEqual(cm.exception.extra["file"], stl_path)
            self.assertEqual(cm.exception.extra["output"], outpath)

            # 2. os.replace PermissionError when pre-existing outpath exists
            with open(outpath, "wb") as fh:
                fh.write(b"existing-good-3mf")
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_produced),
                patch("os.replace", side_effect=PermissionError("locked on overwrite")),
                self.assertRaises(FileError) as cm2,
            ):
                cmd_slice(args)
            self.assertEqual(cm2.exception.exit_code, EXIT_FILE_ERROR)
            with open(outpath, "rb") as fh:
                self.assertEqual(fh.read(), b"existing-good-3mf")

            # 3. os.path.getsize OSError when outpath exists and run failed (produced_validation is None)
            def _write_failed_produced(cmd, *_a, **_k):
                work_dir = cmd[cmd.index("--outputdir") + 1]
                out_name = cmd[cmd.index("--export-3mf") + 1]
                with open(os.path.join(work_dir, out_name), "wb") as fh:
                    fh.write(b"partial")
                return subprocess.CompletedProcess(cmd, 1, stdout="[error] boom", stderr="")

            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_failed_produced),
                patch("os.path.getsize", side_effect=OSError("stat failed")),
                self.assertRaises(FileError) as cm3,
            ):
                cmd_slice(args)
            self.assertEqual(cm3.exception.exit_code, EXIT_FILE_ERROR)

            # 4. os.unlink OSError when rejected produced file cannot be unlinked
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_failed_produced),
                patch("os.unlink", side_effect=PermissionError("cannot unlink")),
                self.assertRaises(FileError) as cm4,
            ):
                cmd_slice(args)
            self.assertEqual(cm4.exception.exit_code, EXIT_FILE_ERROR)

    def test_missing_file_directory_input_and_settings_summary(self):
        import subprocess
        import zipfile

        from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
        from bambu_cli.slicer import cmd_slice

        # Missing file triggers failed_step="parse"
        args_missing = argparse.Namespace(file=None, list_settings=False, json=True)
        with self.assertRaises(BambuError) as cm_missing:
            cmd_slice(args_missing)
        self.assertEqual(cm_missing.exception.exit_code, EXIT_COMMAND_ERROR)
        self.assertEqual(cm_missing.exception.failed_step, "parse")

        with tempfile.TemporaryDirectory() as root:
            # Directory input triggers failed_step="validate" with EXIT_FILE_ERROR
            args_dir = argparse.Namespace(file=root, list_settings=False, json=True)
            with self.assertRaises(BambuError) as cm_dir:
                cmd_slice(args_dir)
            self.assertEqual(cm_dir.exception.exit_code, EXIT_FILE_ERROR)
            self.assertEqual(cm_dir.exception.failed_step, "validate")

            # settings_summary includes copies > 1, support_type, and walls
            stl_path = os.path.join(root, "part.stl")
            with open(stl_path, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            profiles = self._make_profiles(root)
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)

            def _write_multi(cmd, *_a, **_k):
                work_dir = cmd[cmd.index("--outputdir") + 1]
                out_name = cmd[cmd.index("--export-3mf") + 1]
                with zipfile.ZipFile(os.path.join(work_dir, out_name), "w") as zf:
                    zf.writestr("[Content_Types].xml", "<Types/>")
                    zf.writestr("Metadata/plate_1.gcode", "; gcode\n")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            args_summary = argparse.Namespace(
                file=stl_path,
                output=outdir,
                quality="standard",
                copies=3,
                supports=True,
                support_type="tree",
                walls=4,
                json=False,
            )
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_multi),
                patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
            ):
                cmd_slice(args_summary)
            info_msgs = [str(c[0][0]) for c in mock_logger.info.call_args_list if c[0]]
            summary_lines = [m for m in info_msgs if "Slicing part.stl" in m]
            self.assertEqual(len(summary_lines), 1)
            self.assertIn("3 copies", summary_lines[0])
            self.assertIn("supports ON (tree)", summary_lines[0])
            self.assertIn("4 walls", summary_lines[0])

    def test_list_settings_wraps_packed_profiles_error(self):
        from bambu_cli.slicer.cmd import _list_settings
        from bambu_cli.slicer.packed_profiles import PackedProfilesError

        args = argparse.Namespace(json=True, list_settings=True)
        settings = MagicMock()
        settings.profiles_dir = "/tmp/packed"
        err = PackedProfilesError("unsupported packed", extra={"newest_supported_orca": "2.5.3"})
        with (
            patch("bambu_cli.slicer.cmd.resolve_profiles_dir", side_effect=err),
            self.assertRaises(BambuError) as cm,
        ):
            _list_settings(args, settings)
        self.assertEqual(cm.exception.failed_step, "profiles")
        self.assertEqual(cm.exception.extra["profiles_dir"], "/tmp/packed")
        self.assertEqual(cm.exception.extra["newest_supported_orca"], "2.5.3")

    def test_filament_suggestions_capped_and_validation_and_dir_errors(self):
        import subprocess
        import zipfile

        from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
        from bambu_cli.slicer import cmd_slice

        with tempfile.TemporaryDirectory() as root:
            stl_path = os.path.join(root, "part.stl")
            with open(stl_path, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            profiles = self._make_profiles(root)
            for idx in range(2, 6):
                path = os.path.join(profiles, "filament", f"Bambu PLA Basic {idx} @base.json")
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({}, fh)
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)

            # 1. Invalid slice option fails validation before profile lookup
            args_bad_opt = argparse.Namespace(file=stl_path, output=outdir, infill=150, json=True, copies=1)
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                self.assertRaises(BambuError) as cm_opt,
            ):
                cmd_slice(args_bad_opt)
            self.assertEqual(cm_opt.exception.exit_code, EXIT_COMMAND_ERROR)
            self.assertEqual(cm_opt.exception.failed_step, "validate")

            # 2. Output pointing to an existing regular file fails _ensure_output_dir
            file_as_outdir = os.path.join(root, "not_a_dir")
            with open(file_as_outdir, "w", encoding="utf-8") as fh:
                fh.write("occupied")
            args_file_out = argparse.Namespace(file=stl_path, output=file_as_outdir, quality="standard", json=True)
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                self.assertRaises(BambuError) as cm_dir,
            ):
                cmd_slice(args_file_out)
            self.assertEqual(cm_dir.exception.exit_code, EXIT_FILE_ERROR)
            self.assertEqual(cm_dir.exception.failed_step, "validate")
            self.assertIn("Could not prepare output directory", str(cm_dir.exception))

            # 3. Unknown filament typo with >=4 close matches caps suggestions at 3
            args_suggest = argparse.Namespace(
                file=stl_path, output=outdir, quality="standard", filament="PLA Basc", json=True, copies=1
            )
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                self.assertRaises(BambuError) as cm_fil,
            ):
                cmd_slice(args_suggest)
            self.assertEqual(cm_fil.exception.exit_code, EXIT_COMMAND_ERROR)
            self.assertEqual(len(cm_fil.exception.extra["suggestions"]), 3)

            # 4. quality=None defaults to "standard" and supports=True without support_type omits parenthetical
            def _write_ok(cmd, *_a, **_k):
                work_dir = cmd[cmd.index("--outputdir") + 1]
                out_name = cmd[cmd.index("--export-3mf") + 1]
                with zipfile.ZipFile(os.path.join(work_dir, out_name), "w") as zf:
                    zf.writestr("[Content_Types].xml", "<Types/>")
                    zf.writestr("Metadata/plate_1.gcode", "; gcode\n")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            args_none_q = argparse.Namespace(
                file=stl_path, output=outdir, quality=None, supports=True, support_type=None, json=False, copies=1
            )
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_ok),
                patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
            ):
                sliced = cmd_slice(args_none_q)
            self.assertTrue(sliced.endswith("part_sliced.3mf"))
            summary = " ".join(str(c[0][0]) for c in mock_logger.info.call_args_list if c[0])
            self.assertIn("supports ON)", summary)
            self.assertNotIn("supports ON (", summary)

    def test_missing_process_filament_and_corrupt_profile_diagnostics(self):
        from bambu_cli.constants import EXIT_CONFIG_ERROR
        from bambu_cli.slicer import cmd_slice
        from bambu_cli.slicer.profiles import _slicer_executable_problem as real_slicer_problem

        with tempfile.TemporaryDirectory() as root:
            stl_path = os.path.join(root, "part.stl")
            with open(stl_path, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)
            detected_dir = self._make_profiles(os.path.join(root, "detected"))

            # 1. Missing process profile (with and without detected_profiles_dir hint)
            proc_empty = self._make_profiles(os.path.join(root, "no_proc"))
            os.unlink(os.path.join(proc_empty, "process", "0.20mm Standard @BBL P1P.json"))
            args = argparse.Namespace(file=stl_path, output=outdir, quality="standard", json=True, copies=1)
            for candidate, expect_hint in ((detected_dir, True), (None, False)):
                with (
                    settings_ctx(profiles_dir=proc_empty, orca_slicer=orca),
                    patch("bambu_cli.config.detect_profiles_dir", return_value=candidate),
                    patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
                    self.assertRaises(BambuError) as cm_proc,
                ):
                    cmd_slice(args)
                self.assertEqual(cm_proc.exception.exit_code, EXIT_CONFIG_ERROR)
                self.assertEqual(cm_proc.exception.failed_step, "profiles")
                self.assertEqual(cm_proc.exception.extra["detected_profiles_dir"], candidate)
                self.assertEqual(
                    any("Detected OrcaSlicer profiles" in str(c) for c in mock_logger.info.call_args_list),
                    expect_hint,
                )

            # 2. Empty filament directory (with and without detected_profiles_dir hint)
            fil_empty = self._make_profiles(os.path.join(root, "no_fil"))
            fil_file = os.path.join(fil_empty, "filament", "Bambu PLA Basic @base.json")
            os.unlink(fil_file)
            for candidate, expect_hint in ((detected_dir, True), (None, False)):
                with (
                    settings_ctx(profiles_dir=fil_empty, orca_slicer=orca),
                    patch("bambu_cli.config.detect_profiles_dir", return_value=candidate),
                    patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
                    self.assertRaises(BambuError) as cm_fil,
                ):
                    cmd_slice(args)
                self.assertEqual(cm_fil.exception.exit_code, EXIT_CONFIG_ERROR)
                self.assertEqual(cm_fil.exception.extra["profile"], "filament")
                self.assertEqual(
                    any("Detected OrcaSlicer profiles" in str(c) for c in mock_logger.info.call_args_list),
                    expect_hint,
                )

            # 3. Resolved filament file disappears before final existence guard
            vanishing = self._make_profiles(os.path.join(root, "vanishing"))
            vanish_fil = os.path.join(vanishing, "filament", "Bambu PLA Basic @base.json")

            def _unlink_then_check(path):
                if os.path.exists(vanish_fil):
                    os.unlink(vanish_fil)
                return real_slicer_problem(path)

            for candidate, expect_hint in ((detected_dir, True), (None, False)):
                with open(vanish_fil, "w", encoding="utf-8") as fh:
                    json.dump({}, fh)
                with (
                    settings_ctx(profiles_dir=vanishing, orca_slicer=orca),
                    patch("bambu_cli.slicer.cmd._slicer_executable_problem", side_effect=_unlink_then_check),
                    patch("bambu_cli.config.detect_profiles_dir", return_value=candidate),
                    patch("bambu_cli.logging_utils._BACKEND") as mock_logger,
                    self.assertRaises(BambuError) as cm_vanish,
                ):
                    cmd_slice(args)
                self.assertEqual(cm_vanish.exception.exit_code, EXIT_CONFIG_ERROR)
                self.assertEqual(cm_vanish.exception.extra["profile"], "filament")
                self.assertIn("Missing filament profile", str(cm_vanish.exception))
                self.assertEqual(
                    any("Detected OrcaSlicer profiles" in str(c) for c in mock_logger.info.call_args_list),
                    expect_hint,
                )

            # 4. Corrupt machine JSON triggers temp-profile preparation error
            corrupt = self._make_profiles(os.path.join(root, "corrupt"))
            with open(os.path.join(corrupt, "machine", "Bambu Lab P1P 0.4 nozzle.json"), "w", encoding="utf-8") as fh:
                fh.write("{corrupt json")
            with (
                settings_ctx(profiles_dir=corrupt, orca_slicer=orca),
                self.assertRaises(BambuError) as cm_corrupt,
            ):
                cmd_slice(args)
            self.assertEqual(cm_corrupt.exception.exit_code, EXIT_CONFIG_ERROR)
            self.assertEqual(cm_corrupt.exception.failed_step, "profiles")
            self.assertIn("Failed to prepare OrcaSlicer profiles", str(cm_corrupt.exception))

    def test_mkdtemp_oserror_and_operation_control(self):
        import subprocess
        import zipfile

        from bambu_cli.constants import EXIT_FILE_ERROR
        from bambu_cli.operation import OperationCancelled, OperationControl
        from bambu_cli.slicer import cmd_slice

        with tempfile.TemporaryDirectory() as root:
            stl_path = os.path.join(root, "part.stl")
            with open(stl_path, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            profiles = self._make_profiles(root)
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)
            args = argparse.Namespace(file=stl_path, output=outdir, quality="standard", json=True, copies=1)

            # 1. mkdtemp failure surfaces EXIT_FILE_ERROR
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("tempfile.mkdtemp", side_effect=OSError("disk full")),
                self.assertRaises(BambuError) as cm_tmp,
            ):
                cmd_slice(args)
            self.assertEqual(cm_tmp.exception.exit_code, EXIT_FILE_ERROR)
            self.assertEqual(cm_tmp.exception.failed_step, "validate")

            # 2. Pre-cancelled OperationControl aborts before OrcaSlicer starts
            cancelled_ctrl = OperationControl()
            cancelled_ctrl.cancel()
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer") as mock_run,
                self.assertRaises(OperationCancelled),
            ):
                cmd_slice(args, control=cancelled_ctrl)
            mock_run.assert_not_called()

            # 3. Active OperationControl receives Slicing progress update
            events: list[tuple[str, int | None, str | None]] = []
            active_ctrl = OperationControl(on_progress=lambda st, pct, det: events.append((st, pct, det)))

            def _write_ok(cmd, *_a, **_k):
                work_dir = cmd[cmd.index("--outputdir") + 1]
                out_name = cmd[cmd.index("--export-3mf") + 1]
                with zipfile.ZipFile(os.path.join(work_dir, out_name), "w") as zf:
                    zf.writestr("[Content_Types].xml", "<Types/>")
                    zf.writestr("Metadata/plate_1.gcode", "; gcode\n")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_write_ok),
            ):
                cmd_slice(args, control=active_ctrl)
            self.assertIn(("Slicing", 0, "part.stl"), events)

    def test_produced_getsize_and_unlink_oserror_branches(self):
        import subprocess
        import zipfile

        from bambu_cli.constants import EXIT_FILE_ERROR
        from bambu_cli.errors import FileError
        from bambu_cli.slicer import cmd_slice

        real_getsize = os.path.getsize
        real_unlink = os.unlink

        with tempfile.TemporaryDirectory() as root:
            stl_path = os.path.join(root, "part.stl")
            with open(stl_path, "w", encoding="utf-8") as fh:
                fh.write("solid s\nendsolid s\n")
            profiles = self._make_profiles(root)
            orca = self._make_orca(root)
            outdir = os.path.join(root, "out")
            os.makedirs(outdir)
            outpath = os.path.join(outdir, "part_sliced.3mf")
            args = argparse.Namespace(file=stl_path, output=outdir, quality="standard", json=True, copies=1)

            def _writer(returncode: int):
                def _run(cmd, *_a, **_k):
                    work_dir = cmd[cmd.index("--outputdir") + 1]
                    out_name = cmd[cmd.index("--export-3mf") + 1]
                    with zipfile.ZipFile(os.path.join(work_dir, out_name), "w") as zf:
                        zf.writestr("[Content_Types].xml", "<Types/>")
                        zf.writestr("Metadata/plate_1.gcode", "; gcode\n")
                    return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr="")

                return _run

            def _unlink_fail_produced(path, *unlink_args, **unlink_kwargs):
                if ".plate-slice-" in path:
                    raise OSError("locked")
                return real_unlink(path, *unlink_args, **unlink_kwargs)

            # 1. os.replace fails + cleanup os.unlink fails when outpath does not exist yet
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_writer(0)),
                patch("os.replace", side_effect=PermissionError("locked")),
                patch("os.unlink", side_effect=_unlink_fail_produced),
                self.assertRaises(FileError) as cm_new,
            ):
                cmd_slice(args)
            self.assertEqual(cm_new.exception.exit_code, EXIT_FILE_ERROR)

            # Create pre-existing outpath for remaining cases
            with open(outpath, "wb") as fh:
                fh.write(b"existing")

            # 2. os.replace fails + cleanup os.unlink fails when outpath already exists
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_writer(0)),
                patch("os.replace", side_effect=PermissionError("locked")),
                patch("os.unlink", side_effect=_unlink_fail_produced),
                self.assertRaises(FileError) as cm_exist,
            ):
                cmd_slice(args)
            self.assertEqual(cm_exist.exception.exit_code, EXIT_FILE_ERROR)

            # 3. pre_snapshot present + rc=0 + getsize(produced) raises OSError
            def _getsize_fail_produced(path):
                if ".plate-slice-" in path:
                    raise OSError("stat failed")
                return real_getsize(path)

            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_writer(0)),
                patch("os.path.getsize", side_effect=_getsize_fail_produced),
                self.assertRaises(FileError) as cm_stat0,
            ):
                cmd_slice(args)
            self.assertEqual(cm_stat0.exception.exit_code, EXIT_FILE_ERROR)

            # 4. pre_snapshot present + rc=1 + getsize(produced) fails + cleanup unlink fails
            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_writer(1)),
                patch("os.path.getsize", side_effect=_getsize_fail_produced),
                patch("os.unlink", side_effect=_unlink_fail_produced),
                self.assertRaises(FileError) as cm_stat1,
            ):
                cmd_slice(args)
            self.assertEqual(cm_stat1.exception.exit_code, EXIT_FILE_ERROR)

            # 5. pre_snapshot present + rc=1 + 2nd getsize(produced) inside _produced_is_accepted fails + unlink fails
            calls = {"n": 0}

            def _getsize_fail_second(path):
                if ".plate-slice-" in path:
                    calls["n"] += 1
                    if calls["n"] >= 2:
                        raise OSError("vanished on second stat")
                return real_getsize(path)

            with (
                settings_ctx(profiles_dir=profiles, orca_slicer=orca),
                patch("bambu_cli.slicer.cmd._run_orcaslicer", side_effect=_writer(1)),
                patch("os.path.getsize", side_effect=_getsize_fail_second),
                patch("os.unlink", side_effect=_unlink_fail_produced),
                self.assertRaises(FileError) as cm_stat2,
            ):
                cmd_slice(args)
            self.assertEqual(cm_stat2.exception.exit_code, EXIT_FILE_ERROR)


if __name__ == "__main__":
    unittest.main()
