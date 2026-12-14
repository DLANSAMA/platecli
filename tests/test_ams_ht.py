"""AMS HT units: labels, active-tray detection, status, TUI view, mapping refusal."""

import argparse
import logging
from types import SimpleNamespace

import pytest

from bambu_cli.ams import is_ams_ht, parse_ams, tray_label, unit_label
from bambu_cli.commands.status import cmd_status
from bambu_cli.interactive import core
from bambu_cli.job.payload import _parse_print_options
from bambu_cli.tui.services import StatusSnapshot, ams_view


def _payload(tray_now):
    return {
        "gcode_state": "IDLE",
        "ams": {
            "tray_now": str(tray_now),
            "ams": [
                {
                    "id": "0",
                    "humidity": "4",
                    "temp": "25",
                    "tray": [
                        {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF"},
                        {"id": "2", "tray_type": "PETG", "tray_color": "000000FF"},
                    ],
                },
                {
                    "id": "128",
                    "humidity": "3",
                    "temp": "30",
                    "tray": [{"id": "0", "tray_type": "ABS", "tray_color": "FF0000FF"}],
                },
            ],
        },
    }


def test_labels():
    assert (unit_label(0), unit_label(3), unit_label(128), unit_label(135), unit_label(200)) == (
        "A",
        "D",
        "HT-A",
        "HT-H",
        "200",
    )
    assert tray_label(0, 0) == "A1"
    assert tray_label(3, 3) == "D4"
    assert tray_label(128, 0) == "HT-A"
    assert tray_label(135, 0) == "HT-H"
    assert tray_label(200, 0) == "200·1"
    assert is_ams_ht(128) and is_ams_ht("135") and not is_ams_ht(127) and not is_ams_ht(136)


def _active(ams):
    return [(u["id"], t["slot"]) for u in ams["units"] for t in u["trays"] if t["active"]]


def test_parse_ams_active_ht_and_classic():
    ams = parse_ams(_payload(128))
    assert _active(ams) == [(128, 0)]
    assert ams["active_tray"] == 128
    assert _active(parse_ams(_payload(2))) == [(0, 2)]
    ams = parse_ams(_payload(254))
    assert _active(ams) == [] and ams["active_tray"] is None


def test_status_human_output(monkeypatch, caplog):
    printer = SimpleNamespace(status=lambda: _payload(128))
    ctx = SimpleNamespace(printer=lambda: printer)
    with caplog.at_level(logging.INFO):
        cmd_status(argparse.Namespace(json=False, monitor=False), ctx)
    text = caplog.text
    assert "AMS A (humidity 4" in text
    assert "AMS HT-A (humidity 3" in text
    assert "A1: PLA" in text and "A3: PETG" in text
    assert "▶ HT-A: ABS" in text


def test_tui_view():
    snap = StatusSnapshot(ok=True, raw={}, ams=parse_ams(_payload(128)))
    view = ams_view(snap)
    assert [u.title for u in view.units] == ["AMS A", "AMS HT-A"]
    assert [t.label for t in view.units[1].trays] == ["HT-A"]
    assert view.units[1].trays[0].active and not view.units[0].trays[0].active


@pytest.mark.parametrize("tray_now,material,slots", [(128, None, []), (2, "PETG", [2])])
def test_detection_records_slot_only_for_classic(monkeypatch, tray_now, material, slots):
    printer = SimpleNamespace(status=lambda: _payload(tray_now))
    monkeypatch.setattr("bambu_cli.context.RuntimeContext.printer", lambda self: printer)
    monkeypatch.setattr("bambu_cli.context.RuntimeContext.for_request", classmethod(lambda cls, a: cls.__new__(cls)))
    got = []
    assert core.read_loaded_ams_material(argparse.Namespace(), got.append) == material
    assert got == slots


def _opts(mapping):
    return _parse_print_options(argparse.Namespace(ams_mapping=mapping, use_ams=True))


def test_mapping_ht_refused_by_name():
    mapping, err = _opts("128")
    assert mapping is None and "AMS HT trays (128-135)" in err
    assert "AMS HT" in _opts("0,135")[1]
    assert "AMS HT" in _opts("HT-A")[1]
    assert "AMS HT" in _opts("A1,ht-h")[1]
    assert "between 0 and 15" in _opts("16")[1]
    assert _opts("0,1") == ([0, 1], None)
    assert _opts("A1,B2") == ([0, 5], None)
