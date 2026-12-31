from tests.bambu_test_base import *  # noqa: F401,F403
from bambu_cli.errors import BambuError

import contextlib
import pathlib
import subprocess
import tempfile

from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR, VERSION


class TestMain(unittest.TestCase):
    def tearDown(self):
        # main() installs a process-wide RuntimeContext; reset it to the shared
        # baseline so it can't leak into later tests (the pytest suite does this
        # via a conftest fixture, but the CI `unittest` line needs it here).
        install_baseline_context()

    @patch("sys.argv", ["bambu.py", "status"])
    @patch("bambu_cli.commands.cmd_status")
    @patch("bambu_cli.cli.setup_logging")
    @patch("socket.getaddrinfo")
    def test_main_argparse_subcommand(self, mock_getaddrinfo, mock_setup_logging, mock_cmd_status):
        import bambu_cli.bambu

        mock_getaddrinfo.return_value = []
        bambu_cli.cli.main()
        mock_cmd_status.assert_called_once()
        mock_setup_logging.assert_called_once_with(False)

    def test_global_json_before_subcommand_survives_override(self):
        # Regression: subcommands that re-declare --json (status/light/pause/resume)
        # must not clobber the global `--json` placed before the subcommand back to
        # False — the re-declared flag must share the global's argparse.SUPPRESS default.
        import bambu_cli.cli

        parser = bambu_cli.cli.build_parser()
        for argv in (
            ["--json", "status"],
            ["--json", "light", "on"],
            ["--json", "pause"],
            ["--json", "resume"],
            ["--json", "files"],
        ):
            with self.subTest(argv=argv):
                args = parser.parse_args(argv)
                self.assertTrue(getattr(args, "json", False), argv)
        # …and absent when not requested (SUPPRESS default, no clobbering to False).
        self.assertFalse(hasattr(parser.parse_args(["status"]), "json"))

    @patch("sys.argv", ["bambu.py", "--sim", "status"])
    @patch("bambu_cli.commands.cmd_status")
    @patch("bambu_cli.cli.setup_logging")
    def test_main_sim_flag(self, mock_setup_logging, mock_cmd_status):
        import bambu_cli.bambu
        from bambu_cli import context

        bambu_cli.cli.main()
        self.assertTrue(context.get_current().simulation)

    @patch("sys.argv", ["bambu.py", "status"])
    @patch("bambu_cli.cli.logger")
    @patch("sys.exit")
    @patch("socket.getaddrinfo", side_effect=socket.gaierror)
    def test_main_invalid_printer_ip(self, mock_getaddrinfo, mock_exit, mock_logger):
        import bambu_cli.bambu
        from bambu_cli import context
        from bambu_cli.context import RuntimeContext, Settings

        mock_exit.side_effect = SystemExit(1)
        # Install a context with an unresolvable IP; mock load_config so main()
        # doesn't overwrite it from the on-disk config.
        context.set_current(RuntimeContext(settings=Settings(printer_ip="invalid_ip")))
        with patch("bambu_cli.config.load_config", return_value=None):
            with self.assertRaises((SystemExit, BambuError)) as cm:
                bambu_cli.cli.main()

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 1)
        mock_logger.error.assert_called_with("Invalid printer_ip or hostname in config: invalid_ip")

    @patch("sys.argv", ["bambu.py", "status"])
    @patch("bambu_cli.cli.logger")
    @patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.0.2.10", 0))])
    def test_main_accepts_a_resolvable_hostname(self, mock_getaddrinfo, mock_logger):
        """The success half of the hostname check: a name that resolves must reach
        the command. Inverting the check to reject every hostname went unnoticed
        by the suite, which only pinned the failure path above."""
        import bambu_cli.bambu
        from bambu_cli import context, utils
        from bambu_cli.context import RuntimeContext, Settings

        utils._RESOLVE_IP_CACHE.pop("printer.lan", None)
        utils._RESOLVE_IP_INFLIGHT.pop("printer.lan", None)
        context.set_current(RuntimeContext(settings=Settings(printer_ip="printer.lan")))
        with (
            patch("bambu_cli.config.load_config", return_value=None),
            patch("bambu_cli.commands.cmd_status") as mock_status,
        ):
            bambu_cli.cli.main()

        mock_status.assert_called_once()
        for call in mock_logger.error.call_args_list:
            self.assertNotIn("Invalid printer_ip", str(call))
        utils._RESOLVE_IP_CACHE.pop("printer.lan", None)

    @patch("sys.argv", ["bambu.py", "--json", "--sim", "upload", "x.stl"])
    @patch("bambu_cli.cli.setup_logging")
    def test_json_envelope_survives_logger_failure(self, _mock_setup_logging):
        """Verify the try/except fallback in logging_utils.safe_log_error is exercised.

        The critical patch target is bambu_cli.logging_utils.logger (the name binding
        actually used by safe_log_error), NOT bambu_cli.cli.logger (a different object
        that is never called on this path). Patching the wrong target made the mock
        never fire, leaving the fallback path at logging_utils.py:69-76 uncovered.
        """
        import bambu_cli.cli as cli
        import bambu_cli.utils as utils

        utils._JSON_EMITTED = False
        buf = io.StringIO()
        stderr_buf = io.StringIO()
        boom = BambuError("boom", exit_code=EXIT_FILE_ERROR, failed_step="validate")
        with patch("bambu_cli.commands.cmd_upload", side_effect=boom):
            with patch("bambu_cli.logging_utils.logger") as mock_logger:
                mock_logger.error.side_effect = RuntimeError("handler exploded")
                with contextlib.redirect_stdout(buf):
                    with contextlib.redirect_stderr(stderr_buf):
                        with self.assertRaises(SystemExit) as cm:
                            cli.main()
        # The mock must actually have been called — if it wasn't, the test is vacuous.
        mock_logger.error.assert_called()
        # Exit code preserved despite logging failure.
        self.assertEqual(cm.exception.code, EXIT_FILE_ERROR)
        # JSON envelope still emitted to stdout before the logging attempt.
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "boom")
        # Bare-stderr fallback path fired (logging_utils.py:73-74).
        self.assertIn("ERROR", stderr_buf.getvalue())

    def test_lazy_printer_factory_and_ensure_printer_factory_preserve_existing(self):
        import bambu_cli.cli as cli
        from bambu_cli.context import RuntimeContext, Settings, get_printer_factory, set_printer_factory

        prev_factory = get_printer_factory()
        try:
            set_printer_factory(None)
            cli._ensure_printer_factory()
            self.assertIs(get_printer_factory(), cli._lazy_printer_factory)

            ctx = RuntimeContext(settings=Settings(printer_ip="192.0.2.55", serial="SN123"), simulation=True)
            printer = ctx.printer()
            self.assertIsInstance(printer, BambuPrinter)
            self.assertEqual(printer.ip, "192.0.2.55")
            self.assertEqual(printer.serial, "SN123")
            self.assertTrue(printer.simulation_mode)

            def _custom_factory(_ctx):
                return "custom"

            set_printer_factory(_custom_factory)
            cli._ensure_printer_factory()
            self.assertIs(get_printer_factory(), _custom_factory)
        finally:
            set_printer_factory(prev_factory)

    def test_bare_plate_should_launch_wizard_suppresses_version_and_json(self):
        from types import SimpleNamespace

        import bambu_cli.cli as cli

        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            self.assertTrue(cli._bare_plate_should_launch_wizard(SimpleNamespace(cmd=None, version=False, json=False)))
            self.assertFalse(cli._bare_plate_should_launch_wizard(SimpleNamespace(cmd=None, version=True, json=False)))
            self.assertFalse(cli._bare_plate_should_launch_wizard(SimpleNamespace(cmd=None, version=False, json=True)))

    @patch("sys.argv", ["plate", "--version"])
    def test_main_version_plain_prints_version(self):
        import bambu_cli.cli as cli

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main()
        self.assertEqual(buf.getvalue().strip(), f"plate {VERSION}")

    @patch("sys.argv", ["plate", "setup", "--json"])
    @patch("bambu_cli.cli.setup_logging")
    def test_json_setup_noninteractive_success_returns_without_dispatch(self, _mock_setup_logging):
        import bambu_cli.cli as cli

        with (
            patch("sys.stdin.isatty", return_value=False),
            patch("bambu_cli.setup_cmd._cmd_setup_noninteractive") as mock_setup,
            patch("bambu_cli.cli._resolve_command", side_effect=AssertionError("should not dispatch")),
        ):
            cli.main()
        mock_setup.assert_called_once()

    @patch("sys.argv", ["plate", "setup", "--json"])
    @patch("bambu_cli.cli.setup_logging")
    def test_json_setup_noninteractive_unexpected_error_after_emit_skips_duplicate_envelope(self, _mock_setup_logging):
        import bambu_cli.cli as cli
        from bambu_cli.utils import emit_json

        def _emit_then_fail(_args):
            emit_json({"status": "ok", "command": "setup"})
            raise RuntimeError("after emit")

        buf = io.StringIO()
        with (
            patch("sys.stdin.isatty", return_value=False),
            patch("bambu_cli.setup_cmd._cmd_setup_noninteractive", side_effect=_emit_then_fail),
            patch("bambu_cli.cli._safe_log_error") as mock_log_err,
            contextlib.redirect_stdout(buf),
            self.assertRaises(SystemExit) as cm,
        ):
            cli.main()

        self.assertEqual(cm.exception.code, EXIT_COMMAND_ERROR)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload, {"status": "ok", "command": "setup"})
        mock_log_err.assert_called_once_with("Uncaught exception: after emit", exc_info=True)

    @patch("bambu_cli.cli.setup_logging")
    def test_main_handler_system_exit_json_and_plain(self, _mock_setup_logging):
        import bambu_cli.cli as cli

        cases = [
            (["plate", "--json", "--sim", "status"], 2, True),
            (["plate", "--json", "--sim", "status"], 0, False),
            (["plate", "--sim", "status"], 2, False),
        ]
        for argv, exit_code, expect_envelope in cases:
            with self.subTest(argv=argv, exit_code=exit_code):
                buf = io.StringIO()
                with (
                    patch("sys.argv", argv),
                    patch("bambu_cli.commands.cmd_status", side_effect=SystemExit(exit_code)),
                    contextlib.redirect_stdout(buf),
                    self.assertRaises(SystemExit) as cm,
                ):
                    cli.main()
                self.assertEqual(cm.exception.code, exit_code)
                if expect_envelope:
                    payload = json.loads(buf.getvalue())
                    self.assertEqual(payload["status"], "error")
                    self.assertEqual(payload["command"], "status")
                    self.assertEqual(payload["exit_code"], exit_code)
                    self.assertEqual(payload["error"], "status failed; see stderr for details")
                else:
                    self.assertEqual(buf.getvalue(), "")

    @patch("bambu_cli.cli.setup_logging")
    def test_main_handler_unexpected_exception_json_and_plain(self, _mock_setup_logging):
        import bambu_cli.cli as cli

        for json_flag in (True, False):
            argv = ["plate", "--json", "--sim", "status"] if json_flag else ["plate", "--sim", "status"]
            with self.subTest(json_flag=json_flag):
                buf = io.StringIO()
                with (
                    patch("sys.argv", argv),
                    patch("bambu_cli.commands.cmd_status", side_effect=RuntimeError("boom")),
                    patch("bambu_cli.cli._safe_log_error") as mock_log_err,
                    contextlib.redirect_stdout(buf),
                    self.assertRaises(SystemExit) as cm,
                ):
                    cli.main()
                self.assertEqual(cm.exception.code, EXIT_COMMAND_ERROR)
                mock_log_err.assert_called_once_with("Uncaught exception: boom", exc_info=True)
                if json_flag:
                    payload = json.loads(buf.getvalue())
                    self.assertEqual(payload["status"], "error")
                    self.assertEqual(payload["command"], "status")
                    self.assertEqual(payload["exit_code"], EXIT_COMMAND_ERROR)
                    self.assertEqual(payload["error"], "Unexpected error: boom")
                else:
                    self.assertEqual(buf.getvalue(), "")


class TestBambuCmdSetup(unittest.TestCase):
    def setUp(self):
        self.isatty_patcher = patch("sys.stdin.isatty", return_value=True)
        self.isatty_patcher.start()
        self.input_patcher = patch("builtins.input", return_value="")
        self.input_mock_obj = self.input_patcher.start()

    def tearDown(self):
        self.isatty_patcher.stop()
        self.input_patcher.stop()

    @patch("getpass.getpass")
    @patch("bambu_cli.setup_cmd.wizard.logger")
    @patch("bambu_cli.setup_cmd.common.logger")
    @patch("bambu_cli.setup_cmd.wizard.socket.inet_ntoa")
    def test_cmd_setup_zeroconf_success(self, mock_ntoa, mock_common_logger, mock_logger, mock_getpass):
        # Asserts the observable outcome (config content, 0600, no temp litter) rather than
        # the os.open/mock_open write idiom, which is an implementation detail of the
        # secure writer and changed when writes became atomic.
        import sys
        import json
        import tempfile
        import os as _os
        from unittest.mock import patch as _patch

        mock_zc_module = MagicMock()
        mock_zc_class = MagicMock()
        mock_zc_instance = MagicMock()
        mock_zc_class.return_value = mock_zc_instance
        mock_browser_class = MagicMock()

        def fake_browser(zc, type_, listener):
            mock_info = MagicMock()
            mock_info.addresses = [b"\xc0\xa8\x01\x01"]
            mock_info.parsed_addresses.return_value = ["192.168.1.1"]
            mock_zc_instance.get_service_info.return_value = mock_info
            mock_ntoa.return_value = "192.168.1.1"
            listener.add_service(zc, type_, "BBLP-00112233._bblp._tcp.local.")
            return mock_browser_class

        mock_browser_class.side_effect = fake_browser

        mock_zc_module.Zeroconf = mock_zc_class
        mock_zc_module.ServiceBrowser = fake_browser

        sys.modules["zeroconf"] = mock_zc_module

        from bambu_cli.commands import cmd_setup

        mock_getpass.return_value = "12345678"
        self.input_mock_obj.side_effect = [
            "",
            "P1P",
            "",
            "n",
            "y",
        ]  # use this printer? (default yes) first, then confirm inline access_code

        tmpdir = tempfile.mkdtemp()
        cfg_path = _os.path.join(tmpdir, "config.json")
        try:
            with _patch("bambu_cli.setup_cmd.common._config_path", return_value=cfg_path):
                cmd_setup(MagicMock(json=False))

            from bambu_cli.utils import _display_path

            mock_common_logger.info.assert_any_call(f"\n✅ Config saved to {_display_path(cfg_path)}")
            with open(cfg_path, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["printer_ip"], "192.168.1.1")
            self.assertEqual(data["serial"], "00112233")
            self.assertEqual(data["access_code"], "12345678")
            if sys.platform != "win32":
                self.assertEqual(_os.stat(cfg_path).st_mode & 0o777, 0o600)
            self.assertEqual([n for n in _os.listdir(tmpdir) if n.endswith(".tmp")], [])
        finally:
            import shutil as _shutil

            _shutil.rmtree(tmpdir, ignore_errors=True)
            del sys.modules["zeroconf"]

    @patch("bambu_cli.setup_cmd.wizard._prompt_text", return_value="n")
    @patch("bambu_cli.setup_cmd.wizard.logger")
    @patch("sys.exit")
    def test_cmd_setup_zeroconf_no_devices(self, mock_exit, mock_logger, mock_prompt):
        import sys

        mock_zc_module = MagicMock()
        mock_zc_class = MagicMock()
        mock_zc_instance = MagicMock()
        mock_zc_class.return_value = mock_zc_instance

        mock_zc_module.Zeroconf = mock_zc_class
        mock_zc_module.ServiceBrowser = MagicMock()

        sys.modules["zeroconf"] = mock_zc_module

        from bambu_cli.commands import cmd_setup

        mock_exit.side_effect = SystemExit(2)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_setup(MagicMock())

        if isinstance(cm.exception, BambuError):
            self.assertEqual(cm.exception.exit_code, 2)
        mock_logger.warning.assert_called_with(
            "⚠️  No printers found via mDNS. VLANs, VPNs, and firewalls can block local network discovery."
        )
        mock_prompt.assert_called_once()
        del sys.modules["zeroconf"]

    @patch("bambu_cli.setup_cmd.wizard.logger")
    @patch("sys.exit")
    def test_cmd_setup_zeroconf_not_installed(self, mock_exit, mock_logger):
        import sys

        if "zeroconf" in sys.modules:
            del sys.modules["zeroconf"]

        original_import = __import__

        def mocked_import(name, *args, **kwargs):
            if name == "zeroconf":
                raise ImportError("No module named 'zeroconf'")
            return original_import(name, *args, **kwargs)

        import builtins

        builtins.__import__ = mocked_import

        try:
            from bambu_cli.commands import cmd_setup

            mock_exit.side_effect = SystemExit(1)

            with self.assertRaises((SystemExit, BambuError)):
                cmd_setup(MagicMock())

            mock_logger.warning.assert_called_with(
                "⚠️  'zeroconf' package is not installed; network printer auto-discovery is disabled."
            )
        finally:
            builtins.__import__ = original_import


class TestBracketFilenames(unittest.TestCase):
    ROOT = pathlib.Path(__file__).resolve().parents[1]

    def _run(self, argv, tmpdir):
        env = {**os.environ, "COLUMNS": "200", "NO_COLOR": "1"}
        env["XDG_CONFIG_HOME"] = tmpdir
        env.pop("BAMBU_CLI", None)
        return subprocess.run(
            [sys.executable, "-m", "bambu_cli.bambu"] + argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            cwd=str(self.ROOT),
            env=env,
        )

    def test_plain_mode_bracket_filename_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("a[/b]c.stl", "part[v2].stl"):
                with self.subTest(name=name):
                    r = self._run(["--sim", "upload", name], td)
                    self.assertNotIn("MarkupError", r.stderr)
                    self.assertIn(name, r.stderr)
                    self.assertEqual(r.returncode, EXIT_FILE_ERROR, r.stderr)

    def test_json_mode_bracket_filename_emits_valid_envelope(self):
        with tempfile.TemporaryDirectory() as td:
            r = self._run(["--json", "--sim", "upload", "a[/b]c.stl"], td)
            payload = json.loads(r.stdout)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["command"], "upload")
            self.assertEqual(payload["exit_code"], EXIT_FILE_ERROR)
            self.assertEqual(payload["error"], "File not found: a[/b]c.stl")
            self.assertEqual(payload["file"], "a[/b]c.stl")
            self.assertEqual(payload["failed_step"], "validate")
            self.assertEqual(r.returncode, EXIT_FILE_ERROR)


class TestLazyCliParsing(unittest.TestCase):
    def test_parse_cli_args_builds_only_requested_subparser(self):
        from bambu_cli import cliparse

        registered = []
        real_register = cliparse._register_command

        def spy_register(sub, cmd, **kwargs):
            registered.append((cmd, kwargs.get("ams_action")))
            return real_register(sub, cmd, **kwargs)

        with (
            patch.object(cliparse, "_register_command", side_effect=spy_register),
            patch.object(cliparse, "build_parser", side_effect=AssertionError("should not build full parser")),
        ):
            args = cliparse.parse_cli_args(["--sim", "status", "--json"])

        self.assertEqual(registered, [("status", None)])
        self.assertEqual(args.cmd, "status")
        self.assertTrue(args.sim)
        self.assertTrue(args.json)

    def test_parse_cli_args_builds_only_requested_ams_subparser(self):
        import argparse

        from bambu_cli import cliparse

        parser = cliparse.build_parser_for_command("ams", ams_action="set")
        top_subs = next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        self.assertEqual(list(top_subs.keys()), ["ams"])
        ams_subs = next(a.choices for a in top_subs["ams"]._actions if isinstance(a, argparse._SubParsersAction))
        self.assertEqual(list(ams_subs.keys()), ["set"])

        with patch.object(cliparse, "build_parser", side_effect=AssertionError("should not build full parser")):
            args = cliparse.parse_cli_args(
                ["--printer", "studio", "ams", "--sim", "set", "--slot", "0", "--type", "PLA", "--json"]
            )

        self.assertEqual(args.cmd, "ams")
        self.assertEqual(args.ams_action, "set")
        self.assertEqual(args.printer, "studio")
        self.assertTrue(args.sim)
        self.assertTrue(args.json)
        self.assertEqual(args.slot, "0")
        self.assertEqual(args.tray_type, "PLA")

    def test_parse_cli_args_skips_subparsers_for_root_only_invocations(self):
        from bambu_cli import cliparse

        for argv in (["--version"], ["--json", "--version"], ["--version", "--json"], [], ["--json"], ["--sim"]):
            with self.subTest(argv=argv):
                with (
                    patch.object(
                        cliparse, "_register_command", side_effect=AssertionError("should not register subparsers")
                    ),
                    patch.object(cliparse, "build_parser", side_effect=AssertionError("should not build full parser")),
                ):
                    lazy_ns = cliparse.parse_cli_args(argv)
                eager_ns = cliparse.build_parser().parse_args(argv)
                self.assertEqual(vars(lazy_ns), vars(eager_ns))
                self.assertIsNone(lazy_ns.cmd)

    def test_parse_cli_args_matches_build_parser_across_flag_positions(self):
        from bambu_cli import cliparse

        cases = [
            [],
            ["--version"],
            ["--json", "--version"],
            ["--sim", "status", "--json"],
            ["status", "--sim", "--json"],
            ["--json", "status"],
            ["status"],
            ["--printer", "studio", "status"],
            ["status", "--printer", "studio"],
            ["--printer", "status", "files"],
            ["--json", "light", "on"],
            ["light", "off", "--json"],
            ["--json", "pause", "--confirm"],
            ["resume", "--confirm", "--json"],
            ["stop", "--confirm", "--sim"],
            ["--sim", "ams", "status", "--json"],
            ["ams", "status", "--sim", "--json"],
            ["--printer", "studio", "ams", "set", "--slot", "2", "--type", "PETG", "--json"],
            ["ams", "change", "--slot", "1", "--confirm", "--sim"],
            ["ams", "retry-load", "--confirm", "--printer", "studio", "--network-timeout", "10"],
            ["--network-timeout", "5", "upload", "model.3mf", "--dry-run"],
            ["job", "cube.stl", "--dry-run", "--json", "--orient", "auto"],
            ["--verbose", "config", "show"],
            ["--sim", "setup", "--printer-ip", "192.0.2.10"],
            ["--version", "status"],
        ]
        full_parser = cliparse.build_parser()
        for argv in cases:
            with self.subTest(argv=argv):
                expected = vars(full_parser.parse_args(argv))
                actual = vars(cliparse.parse_cli_args(argv))
                self.assertEqual(actual, expected)

    def test_parse_cli_args_help_and_error_fallbacks(self):
        from bambu_cli import cliparse
        from bambu_cli.constants import EXIT_COMMAND_ERROR

        # Top-level --help falls back to full parser and lists all commands.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                cliparse.parse_cli_args(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("status", buf.getvalue())
        self.assertIn("setup", buf.getvalue())

        # Subcommand --help works without building the full parser.
        sub_buf = io.StringIO()
        with (
            patch.object(cliparse, "build_parser", side_effect=AssertionError("should not build full parser")),
            contextlib.redirect_stdout(sub_buf),
            self.assertRaises(SystemExit) as cm,
        ):
            cliparse.parse_cli_args(["ams", "status", "--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--json", sub_buf.getvalue())

        # Unknown subcommand and invalid typed flag emit JSON parse error envelopes with --json.
        for argv in (["--json", "not-a-command"], ["--json", "--network-timeout", "abc", "status"]):
            with self.subTest(argv=argv):
                out_buf = io.StringIO()
                with (
                    patch("sys.argv", ["plate", *argv]),
                    contextlib.redirect_stdout(out_buf),
                    self.assertRaises(SystemExit) as cm,
                ):
                    cliparse.parse_cli_args(argv)
                self.assertEqual(cm.exception.code, EXIT_COMMAND_ERROR)
                payload = json.loads(out_buf.getvalue())
                self.assertEqual(payload["status"], "error")
                self.assertEqual(payload["failed_step"], "parse")
                self.assertEqual(payload["exit_code"], EXIT_COMMAND_ERROR)


if __name__ == "__main__":
    unittest.main()
