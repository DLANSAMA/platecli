"""Printer-side storage layout detection and its effect on every FTP/url path.

The X1/P1 family keeps uploaded print files under ``/model/``; the A1
generation has no ``/model/`` directory at all — files live in the FTP root
and the print command references them as ``ftp:///<name>`` (verified live on
an A1, firmware 01.05.00.00). Every remote path the CLI builds must follow
the detected layout, and the detection itself must never pin a wrong layout
from a transient network failure.
"""

from __future__ import annotations

import argparse
import ftplib
import json
from unittest.mock import MagicMock

import pytest

from tests.bambu_test_base import *  # noqa: F401,F403
from tests.fake_3mf import minimal_3mf


def _printer_with_nlst(side_effect):
    """A BambuPrinter whose FTP sessions answer ``nlst`` with ``side_effect``."""
    printer = _test_printer()
    ftp = MagicMock()
    ftp.nlst.side_effect = side_effect
    cm = MagicMock()
    cm.__enter__.return_value = ftp
    cm.__exit__.return_value = False
    get_ftp = MagicMock(return_value=cm)
    printer.get_ftp_client = get_ftp
    return printer, ftp, get_ftp


# --- storage_layout detection ---------------------------------------------------


def test_model_directory_present_reports_classic_layout():
    printer, ftp, get_ftp = _printer_with_nlst([["a.3mf"]])
    assert printer.storage_layout() == "/model/"
    # Cached: the second call must not open another FTP session.
    assert printer.storage_layout() == "/model/"
    assert get_ftp.call_count == 1
    ftp.nlst.assert_called_once_with("/model/")


def test_missing_model_directory_reports_root_layout():
    printer, ftp, get_ftp = _printer_with_nlst([ftplib.error_perm("550 ")])
    assert printer.storage_layout() == "/"
    assert printer.storage_layout() == "/"
    assert get_ftp.call_count == 1


def test_transient_probe_failure_is_not_cached():
    printer, ftp, get_ftp = _printer_with_nlst([OSError("unreachable")])
    assert printer.storage_layout() == "/model/"
    # The transient answer is not pinned: a later probe can correct it.
    ftp.nlst.side_effect = [["a.3mf"]]
    assert printer.storage_layout() == "/model/"
    assert get_ftp.call_count == 2


def test_non_550_permission_error_is_not_evidence_of_root_layout():
    printer, ftp, _ = _printer_with_nlst([ftplib.error_perm("530 Login incorrect")])
    assert printer.storage_layout() == "/model/"


@pytest.mark.parametrize("reply", ["550 Permission denied", "550 Access restricted", "550 Too many connections"])
def test_550_that_is_not_a_missing_directory_is_not_cached(reply):
    # The FTP root cannot be listed either, so there is no evidence.
    printer, ftp, get_ftp = _printer_with_nlst(
        [ftplib.error_perm(reply), ftplib.error_perm(reply), ftplib.error_perm("550 "), ["a.3mf"]]
    )
    assert printer.storage_layout() == "/model/"
    assert printer._storage_layout is None
    # The next call probes again and can still learn the real layout.
    assert printer.storage_layout() == "/"
    assert get_ftp.call_count == 2


def test_unclear_550_with_a_root_listing_that_has_no_model_selects_the_root_layout():
    printer, _, _ = _printer_with_nlst([ftplib.error_perm("550 Failed to change directory"), ["recorder", "cache"]])
    assert printer.storage_layout() == "/"


def test_unclear_550_with_model_in_the_root_listing_is_not_cached():
    printer, _, _ = _printer_with_nlst([ftplib.error_perm("550 Permission denied"), ["model", "cache"]])
    assert printer.storage_layout() == "/model/"
    assert printer._storage_layout is None


@pytest.mark.parametrize("reply", ["550 ", "550", "550 No such file or directory", "550 /model/: not found"])
def test_missing_directory_replies_select_the_root_layout(reply):
    printer, _, _ = _printer_with_nlst([ftplib.error_perm(reply)])
    assert printer.storage_layout() == "/"


def test_simulation_mode_never_probes():
    printer = _test_printer(simulation_mode=True)
    printer.get_ftp_client = MagicMock(side_effect=AssertionError("sim must not open FTP"))
    assert printer.storage_layout() == "/model/"
    printer.get_ftp_client.assert_not_called()


# --- paths and urls derived from the layout -------------------------------------


def test_remote_file_path_follows_layout():
    printer, ftp, _ = _printer_with_nlst([ftplib.error_perm("550 ")])
    assert printer.remote_file_path("m.gcode.3mf") == "/m.gcode.3mf"


def test_print_url_follows_layout_and_keeps_the_name_raw_on_root():
    # The A1 takes the ftp url path literally (it never decodes %20), so the
    # raw filename is sent — including spaces.
    printer, ftp, _ = _printer_with_nlst([ftplib.error_perm("550 ")])
    assert printer.print_url("m.gcode.3mf") == "ftp:///m.gcode.3mf"
    assert printer.print_url("a b.gcode.3mf") == "ftp:///a b.gcode.3mf"

    printer, ftp, _ = _printer_with_nlst([["a.3mf"]])
    assert printer.print_url("m.gcode.3mf") == "file:///sdcard/model/m.gcode.3mf"
    assert printer.print_url("a b.gcode.3mf") == "file:///sdcard/model/a%20b.gcode.3mf"


def test_generate_print_payload_accepts_explicit_url():
    from bambu_cli.job import generate_print_payload

    payload = json.loads(generate_print_payload("m.3mf", url="ftp:///m.3mf"))
    assert payload["print"]["url"] == "ftp:///m.3mf"
    default = json.loads(generate_print_payload("m.3mf"))
    assert default["print"]["url"] == "file:///sdcard/model/m.3mf"


# --- commands on a root-layout printer ------------------------------------------


class _FakePrinter:
    def __init__(self, model_dir="/model/", files=None):
        self.model_dir = model_dir
        self._files = files or []
        self.uploads = []
        self.deleted = []
        self.last_size_verified = True
        self.simulation_mode = False

    def storage_layout(self, timeout=None, ftp=None):
        return self.model_dir

    def remote_file_path(self, filename, timeout=None):
        return f"{self.model_dir}{filename}"

    def status(self, timeout=None, retries=2, *, require_complete=True, fresh=False):
        return {"gcode_state": "IDLE"}

    def upload_file(self, local, remote, **kwargs):
        self.uploads.append(remote)
        return True

    def delete_file(self, remote, timeout=None):
        self.deleted.append(remote)
        return True

    def list_files(self, remote_dir, timeout=None):
        return list(self._files)


def _upload(tmp_path, printer, name="model.3mf"):
    from bambu_cli.commands.files import cmd_upload

    path = tmp_path / name
    path.write_bytes(minimal_3mf())
    args = argparse.Namespace(file=str(path), dry_run=False, json=False, progress=False)
    return cmd_upload(args, ctx=argparse.Namespace(printer=lambda: printer))


def test_upload_targets_the_ftp_root_on_root_layout(tmp_path):
    printer = _FakePrinter(model_dir="/")
    assert _upload(tmp_path, printer) == "model.3mf"
    assert printer.uploads == ["/model.3mf"]


def test_delete_targets_the_ftp_root_on_root_layout():
    from bambu_cli.commands.files import cmd_delete

    printer = _FakePrinter(model_dir="/")
    args = argparse.Namespace(file="m.3mf", confirm=True, json=False)
    cmd_delete(args, ctx=argparse.Namespace(printer=lambda: printer))
    assert printer.deleted == ["/m.3mf"]


def test_files_listing_on_root_layout_hides_system_entries():
    import contextlib
    import io as _io

    from bambu_cli.commands.files import cmd_files

    printer = _FakePrinter(
        model_dir="/",
        files=["recorder", "logger", "cache", "ipcam", "vase.gcode.3mf", "firmware.zip"],
    )
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_files(
            argparse.Namespace(json=True, path=None),
            ctx=argparse.Namespace(printer=lambda: printer),
        )
    payload = json.loads(buf.getvalue())
    names = [f["name"] for f in payload["files"]]
    assert names == ["vase.gcode.3mf"]
    assert payload["count"] == 1


def test_files_listing_hides_half_finished_uploads_on_both_layouts():
    import contextlib
    import io as _io

    from bambu_cli.commands.files import cmd_files

    for layout in ("/model/", "/"):
        printer = _FakePrinter(model_dir=layout, files=[f"{layout}plate-upload-ab12.part", f"{layout}vase.gcode.3mf"])
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_files(argparse.Namespace(json=True, path=None), ctx=argparse.Namespace(printer=lambda: printer))
        assert [f["name"] for f in json.loads(buf.getvalue())["files"]] == ["vase.gcode.3mf"]


def test_files_listing_on_model_layout_is_unfiltered():
    import contextlib
    import io as _io

    from bambu_cli.commands.files import cmd_files

    printer = _FakePrinter(model_dir="/model/", files=["/model/a.3mf"])
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_files(
            argparse.Namespace(json=True, path=None),
            ctx=argparse.Namespace(printer=lambda: printer),
        )
    payload = json.loads(buf.getvalue())
    assert [f["path"] for f in payload["files"]] == ["/model/a.3mf"]


# --- print dry-run on a root-layout printer -------------------------------------


def test_print_dry_run_finds_the_file_at_the_ftp_root():
    from bambu_cli.protocols.mqtt_print import execute_print_command

    printer, ftp, _ = _printer_with_nlst([ftplib.error_perm("550 "), ["m.gcode.3mf"]])
    printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
    execute_print_command(printer, "payload", "m.gcode.3mf", dry_run=True)
    # The listing ran against the root after the /model/ probe failed.
    assert ftp.nlst.call_args_list[1][0][0] == "/"


def test_print_dry_run_reports_missing_file_on_root_layout():
    from bambu_cli.protocols.mqtt_print import execute_print_command

    printer, ftp, _ = _printer_with_nlst([ftplib.error_perm("550 "), ["other.3mf"]])
    printer.status = MagicMock(return_value={"gcode_state": "IDLE"})
    with pytest.raises(BambuError) as caught:
        execute_print_command(printer, "payload", "m.gcode.3mf", dry_run=True)
    assert caught.value.exit_code == 3
