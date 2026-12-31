"""A doctor run that fails early must not leave an empty capabilities file behind."""

import glob
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bambu_cli.errors import BambuError, ConfigError


def test_failed_doctor_leaves_no_temp_file(tmp_path, monkeypatch):
    from bambu_cli.commands import cmd_doctor

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with patch("bambu_cli.commands.doctor.load_config", side_effect=ConfigError("nope")):
        with pytest.raises(BambuError):
            cmd_doctor(SimpleNamespace(json=False, output=None))
    assert glob.glob(str(tmp_path / "printer_capabilities_*")) == []


def _successful_doctor(tmp_path, monkeypatch, status, output=None):
    import argparse
    import json

    from bambu_cli.commands import cmd_doctor
    from bambu_cli.context import RuntimeContext, Settings

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    printer = SimpleNamespace(
        status=lambda **kw: status,
        get_version=lambda **kw: [{"name": "ota", "sw_ver": "01.00"}],
        get_ftp_client=lambda **kw: __import__("contextlib").nullcontext(SimpleNamespace(peer_fingerprint="ab" * 32)),
        simulation_mode=False,
    )
    ctx = RuntimeContext(settings=Settings(printer_ip="192.0.2.1", serial="SN", printer_model="P1P"))
    ctx._printer = printer
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with (
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ab" * 32),
        patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None),
        patch("bambu_cli.commands.doctor.load_config"),
        redirect_stdout(buf),
    ):
        cmd_doctor(argparse.Namespace(json=True, output=output, verbose=False), ctx=ctx)
    return json.loads(buf.getvalue())


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"hw_ver": "P1P"}, None),
        ({"hw_ver": "P1P", "lights_report": []}, None),
        ({"hw_ver": "P1P", "lights_report": [{"node": "chamber_light", "mode": "on"}]}, True),
        ({"hw_ver": "P1P", "lights_report": [{"node": "work_light", "mode": "on"}]}, False),
    ],
)
def test_chamber_light_comes_from_the_printers_report(tmp_path, monkeypatch, status, expected):
    payload = _successful_doctor(tmp_path, monkeypatch, status)
    assert payload["capabilities"]["capabilities"]["chamber_light"] is expected


def test_successful_doctor_without_output_writes_no_file(tmp_path, monkeypatch):
    payload = _successful_doctor(tmp_path, monkeypatch, {"hw_ver": "P1P"})
    assert "output" not in payload
    assert glob.glob(str(tmp_path / "printer_capabilities_*")) == []


def test_doctor_with_output_writes_that_file(tmp_path, monkeypatch):
    target = tmp_path / "caps.json"
    payload = _successful_doctor(tmp_path, monkeypatch, {"hw_ver": "P1P"}, output=str(target))
    assert target.exists()
    assert payload["output"].endswith("caps.json")
