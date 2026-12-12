"""Tests for the inline access_code deprecation path (P2 security item):

- one-time-per-process runtime warning when access_code is inline and no
  access_code_file is set
- no warning when access_code_file is used, or when there is no config
- preflight warning-severity check surfaces the same remediation hint
- the --migrate-access-code helper moves an inline code into a file
"""

import json
import os
import stat
import unittest
from unittest.mock import patch

import bambu_cli.config as config
import bambu_cli.setup_cmd as setup_cmd
from bambu_cli import bambu
from tests.bambu_test_base import config_ctx
from bambu_cli.errors import BambuError


class ResetWarnFlagMixin:
    def setUp(self):
        super().setUp()
        self._orig_warned = config._INLINE_ACCESS_CODE_WARNED
        config._INLINE_ACCESS_CODE_WARNED = False

    def tearDown(self):
        config._INLINE_ACCESS_CODE_WARNED = self._orig_warned
        super().tearDown()


class TestInlineAccessCodeWarning(ResetWarnFlagMixin, unittest.TestCase):
    def test_warns_once_when_inline_only(self):
        with config_ctx({"access_code": "SECRET123"}):
            with self.assertLogs("bambu", level="WARNING") as cm:
                config.load_access_code()
                config.load_access_code()
        warnings = [line for line in cm.output if "inline access_code" in line]
        self.assertEqual(len(warnings), 1)
        self.assertNotIn("SECRET123", "\n".join(cm.output))

    def test_no_warning_when_access_code_file_used(self):
        with (
            config_ctx({"access_code_file": "/tmp/does-not-matter"}),
            patch("bambu_cli.paths.expand_path", return_value="/tmp/does-not-matter"),
            patch("builtins.open", side_effect=lambda *a, **k: _fake_file("filecode\n")),
        ):
            # assertNoLogs needs Python 3.10+; assert via the logger mock instead.
            with patch.object(config.logger, "warning") as mock_warn:
                config.load_access_code()
            mock_warn.assert_not_called()

    def test_both_inline_and_file_uses_file_and_warns_of_conflict(self):
        # Security fix (audit): when BOTH keys are present the FILE wins (matching
        # the migration story) and a loud conflict warning is emitted, instead of
        # silently authenticating with a possibly-stale inline value.
        with (
            config_ctx({"access_code": "STALE_INLINE", "access_code_file": "/tmp/somewhere"}),
            patch("bambu_cli.paths.expand_path", return_value="/tmp/somewhere"),
            patch("builtins.open", side_effect=lambda *a, **k: _fake_file("FRESH_FILE\n")),
        ):
            with self.assertLogs("bambu", level="WARNING") as cm:
                code = config.load_access_code()
        self.assertEqual(code, "FRESH_FILE")
        joined = "\n".join(cm.output)
        self.assertIn("BOTH", joined)
        self.assertNotIn("STALE_INLINE", joined)

    def test_no_warning_with_no_config(self):
        # Simulation / no-config: empty config, neither key present -> error path,
        # not the deprecation warning.
        with config_ctx({}):
            with self.assertRaises((SystemExit, BambuError)):
                with patch.object(config.logger, "warning") as mock_warn:
                    config.load_access_code()
        mock_warn.assert_not_called()


def _fake_file(contents):
    import io

    return io.StringIO(contents)


@unittest.skipIf(os.name == "nt", "POSIX permission enforcement only")
class TestAccessCodeFilePermissionEnforcement(unittest.TestCase):
    """load_access_code() tightens a group/world-readable secret file to 0600."""

    def setUp(self):
        import tempfile

        self.tmpdir = tempfile.mkdtemp()
        self.access_code_file = os.path.join(self.tmpdir, "access_code")
        with open(self.access_code_file, "w", encoding="utf-8") as f:
            f.write("SECRET123\n")

    def _mode(self):
        return stat.S_IMODE(os.stat(self.access_code_file).st_mode)

    def test_loose_permissions_are_enforced_to_0600(self):
        os.chmod(self.access_code_file, 0o644)
        with config_ctx({"access_code_file": self.access_code_file}):
            with self.assertLogs("bambu", level="WARNING") as cm:
                code = config.load_access_code()
        self.assertEqual(code, "SECRET123")
        self.assertEqual(self._mode(), 0o600)
        joined = "\n".join(cm.output)
        self.assertIn("insecure", joined)
        self.assertNotIn("SECRET123", joined)

    def test_already_restricted_file_is_not_warned(self):
        os.chmod(self.access_code_file, 0o600)
        with config_ctx({"access_code_file": self.access_code_file}):
            with patch.object(config.logger, "warning") as mock_warn:
                code = config.load_access_code()
        self.assertEqual(code, "SECRET123")
        self.assertEqual(self._mode(), 0o600)
        mock_warn.assert_not_called()


class TestPreflightAccessCodeCheck(unittest.TestCase):
    def test_inline_access_code_warning_shape(self):
        cfg = {
            "printer_ip": "127.0.0.1",
            "serial": "MOCK",
            "access_code": "SECRET123",
        }
        with (
            patch("bambu_cli.setup_cmd.preflight.load_config", return_value=cfg),
            patch("bambu_cli.setup_cmd.preflight._config_path", return_value="/tmp/config.json"),
            patch("bambu_cli.setup_cmd.preflight._display_path", side_effect=lambda p: p),
            patch("bambu_cli.slicer.cmd._slicer_executable_problem", return_value=None),
            patch("os.path.isdir", return_value=True),
            patch("shutil.which", return_value=None),
        ):
            checks = setup_cmd.collect_preflight_checks()
        access_checks = [c for c in checks if c["name"] == "access-code"]
        self.assertEqual(len(access_checks), 1)
        check = access_checks[0]
        self.assertEqual(check["status"], "warning")
        self.assertIn("status", check)
        self.assertIn("name", check)
        self.assertIn("message", check)
        self.assertIn("inline access_code", check["message"])
        self.assertIn("migrate-access-code", check["message"])
        self.assertNotIn("SECRET123", check["message"])


class TestMigrateAccessCode(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmpdir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.tmpdir, "config.json")
        self.access_code_file = os.path.join(self.tmpdir, "access_code")

    def _write_config(self, data):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_happy_path_moves_inline_code_to_file(self):
        self._write_config(
            {
                "printer_ip": "127.0.0.1",
                "serial": "MOCK",
                "access_code": "SECRET123",
            }
        )
        result = setup_cmd.migrate_access_code(
            config_path=self.config_path,
            access_code_file_path=self.access_code_file,
        )
        self.assertEqual(result["status"], "migrated")

        with open(self.config_path, encoding="utf-8") as f:
            new_cfg = json.load(f)
        self.assertNotIn("access_code", new_cfg)
        self.assertEqual(new_cfg["access_code_file"], self.access_code_file)

        with open(self.access_code_file, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "SECRET123")

        if os.name != "nt":  # chmod(0o600) can't restrict group/other bits on Windows
            mode = stat.S_IMODE(os.stat(self.access_code_file).st_mode)
            self.assertEqual(mode, 0o600)

    def test_noop_when_no_inline_code_present(self):
        self._write_config(
            {
                "printer_ip": "127.0.0.1",
                "serial": "MOCK",
            }
        )
        result = setup_cmd.migrate_access_code(
            config_path=self.config_path,
            access_code_file_path=self.access_code_file,
        )
        self.assertEqual(result["status"], "noop")
        self.assertFalse(os.path.exists(self.access_code_file))
        with open(self.config_path, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertNotIn("access_code_file", cfg)

    def test_noop_when_access_code_file_set_and_no_inline(self):
        existing_file = os.path.join(self.tmpdir, "existing_secret")
        with open(existing_file, "w", encoding="utf-8") as f:
            f.write("already-there\n")
        self._write_config(
            {
                "printer_ip": "127.0.0.1",
                "serial": "MOCK",
                "access_code_file": existing_file,
            }
        )
        result = setup_cmd.migrate_access_code(
            config_path=self.config_path,
            access_code_file_path=self.access_code_file,
        )
        self.assertEqual(result["status"], "noop")
        with open(self.config_path, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertNotIn("access_code", cfg)
        self.assertEqual(cfg["access_code_file"], existing_file)

    def test_strips_stale_inline_when_access_code_file_already_set(self):
        # Security fix (audit): a both-keys config is exactly what migration
        # exists to clean up. Instead of no-op'ing (leaving the plaintext inline
        # secret forever), strip the stale inline key and keep the file.
        existing_file = os.path.join(self.tmpdir, "existing_secret")
        with open(existing_file, "w", encoding="utf-8") as f:
            f.write("already-there\n")
        self._write_config(
            {
                "printer_ip": "127.0.0.1",
                "serial": "MOCK",
                "access_code": "SECRET123",
                "access_code_file": existing_file,
            }
        )
        result = setup_cmd.migrate_access_code(
            config_path=self.config_path,
            access_code_file_path=self.access_code_file,
        )
        self.assertEqual(result["status"], "migrated")
        with open(self.config_path, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertNotIn("access_code", cfg)
        self.assertEqual(cfg["access_code_file"], existing_file)
        # The file the config already pointed to is untouched.
        with open(existing_file, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "already-there")
        # No plaintext-secret .bak left behind.
        self.assertFalse(os.path.exists(self.config_path + ".bak"))

    def test_error_when_target_file_already_exists(self):
        self._write_config(
            {
                "printer_ip": "127.0.0.1",
                "serial": "MOCK",
                "access_code": "SECRET123",
            }
        )
        with open(self.access_code_file, "w", encoding="utf-8") as f:
            f.write("pre-existing\n")
        result = setup_cmd.migrate_access_code(
            config_path=self.config_path,
            access_code_file_path=self.access_code_file,
        )
        self.assertEqual(result["status"], "error")
        with open(self.config_path, encoding="utf-8") as f:
            cfg = json.load(f)
        # Config must be untouched on error.
        self.assertEqual(cfg["access_code"], "SECRET123")
        self.assertNotIn("access_code_file", cfg)
        with open(self.access_code_file, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "pre-existing")


class TestPromptAccessCodeFilePathDeprecation(unittest.TestCase):
    def test_opt_out_warns_and_requires_confirmation(self):
        from argparse import Namespace
        from bambu_cli.setup_cmd import common as common_mod

        args = Namespace(json=False)
        with (
            patch.object(common_mod, "_default_access_code_file_path", return_value="/tmp/access_code"),
            patch.object(common_mod, "_prompt_text", side_effect=["n", ""]),
            self.assertLogs("bambu", level="WARNING") as cm,
        ):
            path = common_mod._prompt_access_code_file_path(args)
        # Declining confirmation keeps file storage
        self.assertEqual(path, "/tmp/access_code")
        joined = "\n".join(cm.output)
        self.assertIn("inline access_code", joined)
        self.assertIn("deprecated", joined)

    def test_opt_out_confirmed_returns_none_after_warning(self):
        from argparse import Namespace
        from bambu_cli.setup_cmd import common as common_mod

        args = Namespace(json=False)
        with (
            patch.object(common_mod, "_default_access_code_file_path", return_value="/tmp/access_code"),
            patch.object(common_mod, "_prompt_text", side_effect=["n", "y"]),
            self.assertLogs("bambu", level="WARNING") as cm,
        ):
            path = common_mod._prompt_access_code_file_path(args)
        self.assertIsNone(path)
        joined = "\n".join(cm.output)
        self.assertIn("inline access_code", joined)
        self.assertIn("migrate-access-code", joined)

    def test_invalid_choice_retries_then_accepts_default(self):
        from argparse import Namespace
        from bambu_cli.setup_cmd import common as common_mod

        args = Namespace(json=False)
        with (
            patch.object(common_mod, "_default_access_code_file_path", return_value="/tmp/access_code"),
            patch.object(common_mod, "_prompt_text", side_effect=["maybe", "y"]),
        ):
            path = common_mod._prompt_access_code_file_path(args)
        self.assertEqual(path, "/tmp/access_code")


if __name__ == "__main__":
    unittest.main()
