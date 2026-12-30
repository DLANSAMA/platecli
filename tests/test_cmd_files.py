"""Remote file commands: listing and deletion."""

from tests.bambu_test_base import *  # noqa: F401,F403


class TestBambuCmdFiles(unittest.TestCase):
    def _printer_with_ftp(self, mock_get_printer, mock_get_ftp):
        printer = _test_printer()
        printer.get_ftp_client = mock_get_ftp
        # Layout probe already answered (no FTP round-trip in these tests).
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer
        return printer

    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_files_success(self, mock_logger, mock_get_printer):
        from bambu_cli.commands import cmd_files

        args = MagicMock()
        args.json = False
        mock_ftp = MagicMock()
        mock_get_ftp = MagicMock()
        # Mock the context manager behavior
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        mock_ftp.nlst.return_value = ["file1.3mf", "file2.3mf"]
        self._printer_with_ftp(mock_get_printer, mock_get_ftp)

        cmd_files(args)

        mock_get_ftp.assert_called_once()
        mock_ftp.nlst.assert_called_once_with("/model/")
        # __exit__ should be called when using context manager
        mock_get_ftp.return_value.__exit__.assert_called_once()
        mock_logger.info.assert_any_call("📁 Files on printer:")
        mock_logger.info.assert_any_call("   file1.3mf")
        mock_logger.info.assert_any_call("   file2.3mf")

    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_files_empty(self, mock_logger, mock_get_printer):
        from bambu_cli.commands import cmd_files

        args = MagicMock()
        args.json = False
        mock_ftp = MagicMock()
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        mock_ftp.nlst.return_value = []
        self._printer_with_ftp(mock_get_printer, mock_get_ftp)

        cmd_files(args)

        mock_get_ftp.assert_called_once()
        mock_ftp.nlst.assert_called_once_with("/model/")
        mock_get_ftp.return_value.__exit__.assert_called_once()
        mock_logger.info.assert_called_with("No files on printer.")

    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_files_error(self, mock_exit, mock_logger, mock_get_printer):
        from bambu_cli.commands import cmd_files

        args = MagicMock()
        args.json = False
        mock_ftp = MagicMock()
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        mock_ftp.nlst.side_effect = OSError("FTP Error")
        self._printer_with_ftp(mock_get_printer, mock_get_ftp)
        mock_exit.side_effect = SystemExit(2)

        with self.assertRaises(BambuError) as cm:
            cmd_files(args)

        mock_get_ftp.assert_called_once()
        mock_ftp.nlst.assert_called_once_with("/model/")
        self.assertIn("Failed to list files", str(cm.exception))

    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_files_get_ftp_error(self, mock_exit, mock_logger, mock_get_printer):
        from bambu_cli.commands import cmd_files

        args = MagicMock()
        args.json = False
        mock_get_ftp = MagicMock(side_effect=OSError("Connection Failed"))
        self._printer_with_ftp(mock_get_printer, mock_get_ftp)
        mock_exit.side_effect = SystemExit(2)

        with self.assertRaises(BambuError) as cm:
            cmd_files(args)

        mock_get_ftp.assert_called_once()
        self.assertIn("Failed to list files", str(cm.exception))


class TestBambuCmdDelete(unittest.TestCase):
    @patch("bambu_cli.printer.BambuPrinter.get_ftp_client")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_delete_no_confirm(self, mock_exit, mock_logger, mock_get_ftp):
        from bambu_cli.commands import cmd_delete

        args = MagicMock()
        args.file = "test.3mf"
        args.confirm = False

        mock_exit.side_effect = SystemExit(5)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            cmd_delete(args)

        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)
        mock_get_ftp.assert_not_called()
        mock_logger.warning.assert_called_once_with(
            "⚠️  This will DELETE 'test.3mf' from the printer. Add --confirm to proceed."
        )

    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_delete_success(self, mock_logger, mock_get_printer):
        from bambu_cli.commands import cmd_delete

        args = MagicMock()
        args.file = "test.3mf"
        args.confirm = True
        args.json = False
        mock_ftp = MagicMock()
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        printer = _test_printer()
        # delete asks the printer what it is printing first; answer locally.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer

        cmd_delete(args)

        mock_get_ftp.assert_called_once()
        mock_ftp.delete.assert_called_once_with("/model/test.3mf")
        mock_logger.info.assert_called_once_with("🗑️  Deleted test.3mf from printer")

    @patch("bambu_cli.printer.get_printer")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("sys.exit")
    def test_cmd_delete_error(self, mock_exit, mock_logger, mock_get_printer):
        from bambu_cli.commands import cmd_delete

        args = MagicMock()
        args.file = "test.3mf"
        args.confirm = True
        args.json = False
        mock_ftp = MagicMock()
        mock_get_ftp = MagicMock()
        mock_get_ftp.return_value.__enter__.return_value = mock_ftp
        mock_ftp.delete.side_effect = OSError("Delete Error")
        printer = _test_printer()
        # delete asks the printer what it is printing first; answer locally.
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.get_ftp_client = mock_get_ftp
        printer.storage_layout = MagicMock(return_value="/model/")
        mock_get_printer.return_value = printer
        mock_exit.side_effect = SystemExit(2)

        with self.assertRaises(BambuError) as cm:
            cmd_delete(args)

        mock_get_ftp.assert_called_once()
        mock_ftp.delete.assert_called_once_with("/model/test.3mf")
        self.assertIn("Delete", str(cm.exception))


class TestBambuCmdFilesAndDeleteJsonEdges(unittest.TestCase):
    def test_cmd_files_json_model_dir(self):
        from bambu_cli.commands import cmd_files

        printer = _test_printer()
        printer.storage_layout = MagicMock(return_value="/model/")
        printer.list_files = MagicMock(return_value=["/model/a.3mf", "/model/b.gcode"])
        ctx = MagicMock()
        ctx.printer.return_value = printer
        args = MagicMock(json=True)
        buf = io.StringIO()

        with (
            patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
            patch("sys.stdout", buf),
        ):
            cmd_files(args, ctx=ctx)

        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["command"], "files")
        self.assertEqual(payload["count"], 2)
        self.assertEqual(
            payload["files"],
            [
                {"name": "a.3mf", "path": "/model/a.3mf"},
                {"name": "b.gcode", "path": "/model/b.gcode"},
            ],
        )

    def test_cmd_files_json_root_layout_filters_non_print_ready(self):
        from bambu_cli.commands import cmd_files

        printer = _test_printer()
        printer.storage_layout = MagicMock(return_value="/")
        printer.list_files = MagicMock(
            return_value=["/recorder", "/ipcam", "/ota.bin", "/benchy.gcode.3mf", "/a.gcode"]
        )
        ctx = MagicMock()
        ctx.printer.return_value = printer
        args = MagicMock(json=True)
        buf = io.StringIO()

        with (
            patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
            patch("sys.stdout", buf),
        ):
            cmd_files(args, ctx=ctx)

        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["count"], 2)
        self.assertEqual([item["name"] for item in payload["files"]], ["benchy.gcode.3mf", "a.gcode"])

    def test_cmd_delete_rejects_leading_dash_filename_before_confirm(self):
        from bambu_cli.commands import cmd_delete
        from bambu_cli.constants import EXIT_FILE_ERROR

        printer = _test_printer()
        printer.delete_file = MagicMock()
        ctx = MagicMock()
        ctx.printer.return_value = printer
        args = MagicMock(file="-name.3mf", confirm=False, json=True)
        buf = io.StringIO()

        with (
            patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
            patch("sys.stdout", buf),
            self.assertRaises(BambuError) as cm,
        ):
            cmd_delete(args, ctx=ctx)

        self.assertEqual(cm.exception.exit_code, EXIT_FILE_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")
        self.assertEqual(cm.exception.extra, {"file": "-name.3mf", "deleted": False})
        self.assertEqual(buf.getvalue(), "")
        printer.delete_file.assert_not_called()

    def test_cmd_delete_no_confirm_json_envelope(self):
        from bambu_cli.commands import cmd_delete
        from bambu_cli.constants import EXIT_COMMAND_ERROR

        args = MagicMock(file="test.3mf", confirm=False, json=True, printer=None, sim=False)
        buf = io.StringIO()
        ctx = MagicMock()

        with (
            patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
            patch("sys.stdout", buf),
            self.assertRaises(BambuError) as cm,
        ):
            cmd_delete(args, ctx=ctx)

        self.assertEqual(cm.exception.exit_code, EXIT_COMMAND_ERROR)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "confirmation_required")
        self.assertEqual(payload["command"], "delete")
        self.assertEqual(payload["file"], "test.3mf")
        self.assertFalse(payload["deleted"])
        self.assertEqual(payload["next_command"], ["delete", "test.3mf", "--confirm", "--json"])

    def test_cmd_delete_success_json_and_false_return(self):
        from bambu_cli.commands import cmd_delete
        from bambu_cli.constants import EXIT_NETWORK_ERROR

        printer = _test_printer()
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
        printer.storage_layout = MagicMock(return_value="/model/")
        printer.delete_file = MagicMock(return_value=True)
        ctx = MagicMock()
        ctx.printer.return_value = printer
        args = MagicMock(file="test.3mf", confirm=True, json=True)
        buf = io.StringIO()

        with (
            patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
            patch("sys.stdout", buf),
        ):
            cmd_delete(args, ctx=ctx)

        payload = json.loads(buf.getvalue())
        self.assertEqual(payload, {"status": "deleted", "command": "delete", "file": "test.3mf", "deleted": True})

        printer.delete_file = MagicMock(return_value=False)
        with (
            patch("bambu_cli.logging_utils._BACKEND", MagicMock()),
            self.assertRaises(BambuError) as cm,
        ):
            cmd_delete(args, ctx=ctx)

        self.assertEqual(cm.exception.exit_code, EXIT_NETWORK_ERROR)
        self.assertEqual(cm.exception.failed_step, "ftps")
        self.assertEqual(cm.exception.extra, {"file": "test.3mf", "deleted": False})
