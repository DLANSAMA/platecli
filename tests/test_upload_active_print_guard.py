"""`upload` and `delete` must not touch the file the printer is printing right now.

Replacing ``/model/<name>`` while it is the file of the running print (re-running
``job`` on the same model while the last one prints) would pull the file out from
under the printer. What the firmware then does is unverified on hardware, so the
command asks the printer first and refuses. The check fails closed: when the
printer's status cannot be read, the command is refused, except for an upload
of a name that does not exist on the printer yet.
"""

from __future__ import annotations

import argparse

import pytest

from bambu_cli.constants import EXIT_PRINTER_ERROR
from bambu_cli.errors import AuthError, BambuError, PrinterStatusIncomplete, TLSError
from tests.fake_3mf import minimal_3mf


class _Printer:
    def __init__(self, status=None, status_error=None, exists=True):
        self._status = status
        self._status_error = status_error
        self._exists = exists
        self.uploads = []
        self.deleted = []
        self.fresh_seen = []
        self.last_size_verified = True
        self.simulation_mode = False
        self.model_dir = "/model/"

    def status(self, timeout=None, retries=2, *, require_complete=True, fresh=False):
        self.fresh_seen.append(fresh)
        if self._status_error:
            raise self._status_error
        return self._status

    def remote_file_exists(self, remote_path, timeout=None):
        if isinstance(self._exists, BaseException):
            raise self._exists
        return self._exists

    def delete_file(self, remote_path, timeout=None):
        self.deleted.append(remote_path)
        return True

    def storage_layout(self, timeout=None, ftp=None):
        return self.model_dir

    def remote_file_path(self, filename, timeout=None):
        return f"{self.model_dir}{filename}"

    def upload_file(self, local, remote, **kwargs):
        self.uploads.append(remote)
        return True


def _upload(tmp_path, printer, name="model.3mf"):
    from bambu_cli.commands.files import cmd_upload

    path = tmp_path / name
    path.write_bytes(minimal_3mf())
    args = argparse.Namespace(file=str(path), dry_run=False, json=False, progress=False)
    return cmd_upload(args, ctx=argparse.Namespace(printer=lambda: printer))


@pytest.mark.parametrize(
    "status",
    [
        {"gcode_state": "RUNNING", "subtask_name": "model.3mf"},
        {"gcode_state": "PAUSE", "subtask_name": "model"},
        {"gcode_state": "PREPARE", "gcode_file": "/sdcard/model/model.3mf"},
        {"gcode_state": "RUNNING", "gcode_file": "model.3mf"},
        # Printing, but the report names no file: it may be this one.
        {"gcode_state": "RUNNING", "mc_percent": 4, "bed_temper": 60, "nozzle_temper": 220},
        {"gcode_state": "PAUSE", "subtask_name": "", "gcode_file": None},
        # The plate inside the 3MF, not which 3MF.
        {"gcode_state": "RUNNING", "gcode_file": "/data/Metadata/plate_1.gcode"},
        # A state this version does not know is not "idle".
        {"gcode_state": "CALIBRATING", "subtask_name": "model.3mf"},
        {"gcode_state": " running ", "subtask_name": "model.3mf"},
    ],
)
def test_refuses_to_replace_the_file_being_printed(tmp_path, status):
    printer = _Printer(status=status)
    with pytest.raises(BambuError) as caught:
        _upload(tmp_path, printer)
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert "printing" in str(caught.value)
    assert printer.uploads == []


@pytest.mark.parametrize(
    "status",
    [
        {"gcode_state": "RUNNING", "subtask_name": "other.3mf", "gcode_file": "/sdcard/model/other.3mf"},
        {"gcode_state": "IDLE", "subtask_name": "model.3mf"},
        {"gcode_state": "FINISH", "subtask_name": "model.3mf"},
    ],
)
def test_uploads_when_that_file_is_not_printing(tmp_path, status):
    printer = _Printer(status=status)
    assert _upload(tmp_path, printer) == "model.3mf"
    assert printer.uploads == ["/model/model.3mf"]


def test_the_guard_asks_for_a_fresh_status(tmp_path):
    printer = _Printer(status={"gcode_state": "IDLE"})
    _upload(tmp_path, printer)
    assert printer.fresh_seen == [True]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status_error": OSError("mqtt down")},
        {"status_error": PrinterStatusIncomplete("only deltas")},
        {"status": None},
        {"status": {}},
        {"status": {"mc_percent": 4, "bed_temper": 60}},
    ],
)
def test_unreadable_status_refuses_to_replace_an_existing_file(tmp_path, kwargs):
    for exists in (True, None):
        printer = _Printer(exists=exists, **kwargs)
        with pytest.raises(BambuError) as caught:
            _upload(tmp_path, printer)
        assert caught.value.exit_code == EXIT_PRINTER_ERROR
        assert "Try again when the printer answers" in str(caught.value)
        assert caught.value.extra["printer_status"] == "unknown"
        assert printer.uploads == []


def test_unreadable_status_still_uploads_a_name_that_does_not_exist_yet(tmp_path):
    printer = _Printer(status_error=OSError("mqtt down"), exists=False)
    assert _upload(tmp_path, printer) == "model.3mf"
    assert printer.uploads == ["/model/model.3mf"]


def test_unreadable_status_and_unreadable_listing_refuses(tmp_path):
    printer = _Printer(status_error=OSError("mqtt down"), exists=OSError("ftps down"))
    with pytest.raises(BambuError):
        _upload(tmp_path, printer)
    assert printer.uploads == []


@pytest.mark.parametrize("error", [TLSError("pin", transport="mqtt", reason="pin_mismatch"), AuthError("bad code")])
def test_pin_and_login_errors_are_not_hidden_as_unknown_status(tmp_path, error):
    printer = _Printer(status_error=error, exists=False)
    with pytest.raises(type(error)):
        _upload(tmp_path, printer)
    assert printer.uploads == []


def _delete(printer, name="model.3mf"):
    from bambu_cli.commands.files import cmd_delete

    args = argparse.Namespace(file=name, confirm=True, json=False)
    return cmd_delete(args, ctx=argparse.Namespace(printer=lambda: printer))


def test_delete_refuses_the_file_being_printed(tmp_path):
    printer = _Printer(status={"gcode_state": "RUNNING", "subtask_name": "model.3mf"})
    with pytest.raises(BambuError) as caught:
        _delete(printer)
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert printer.deleted == []


def test_delete_refuses_when_status_is_unreadable(tmp_path):
    printer = _Printer(status_error=OSError("mqtt down"), exists=False)
    with pytest.raises(BambuError) as caught:
        _delete(printer)
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert printer.deleted == []


def test_delete_goes_ahead_when_another_file_is_printing(tmp_path):
    printer = _Printer(status={"gcode_state": "RUNNING", "subtask_name": "other.3mf"})
    _delete(printer)
    assert printer.deleted == ["/model/model.3mf"]


class _DeltaFirstPrinter(_Printer):
    """Mid-print the first report is usually a delta with no state or file name."""

    def status(self, timeout=None, retries=2, *, require_complete=True, fresh=False):
        if not require_complete:
            return {"mc_percent": 4, "bed_temper": 60.5}
        return {
            "gcode_state": "RUNNING",
            "subtask_name": "model.3mf",
            "mc_percent": 4,
            "bed_temper": 60.5,
            "nozzle_temper": 220,
        }


def test_a_delta_first_report_does_not_let_the_upload_through(tmp_path):
    printer = _DeltaFirstPrinter()
    with pytest.raises(BambuError) as caught:
        _upload(tmp_path, printer)
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert printer.uploads == []


def test_file_listing_does_not_pass_terminal_escapes(capsys, monkeypatch):
    from bambu_cli.commands.files import cmd_files

    class _ListingPrinter:
        simulation_mode = False

        def storage_layout(self, timeout=None, ftp=None):
            return "/model/"

        def list_files(self, *args, **kwargs):
            return ["\x1b]52;c;ZWNobw==\x07evil.3mf", "\x1b[2Jcube.3mf"]

    cmd_files(
        argparse.Namespace(json=False, path=None),
        ctx=argparse.Namespace(printer=lambda: _ListingPrinter()),
    )
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out + captured.err
