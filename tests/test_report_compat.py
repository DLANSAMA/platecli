"""Unit tests of ``normalize_report`` and ``developer_mode`` (no printer, no MQTT)."""

from __future__ import annotations

import copy

import pytest

from bambu_cli.report_compat import developer_mode, normalize_report

NOZZLE_KEYS = ("nozzle_temper", "nozzle_target_temper")


def _packed(current, target):
    return (target << 16) | current


def _extruder(*entries, state=None):
    extruder = {"info": [{"id": ident, "temp": temp} for ident, temp in entries]}
    if state is not None:
        extruder["state"] = state
    return {"device": {"extruder": extruder}}


def _nozzle_keys(report):
    return {key: report[key] for key in NOZZLE_KEYS if key in report}


# --- nozzle -------------------------------------------------------------------


def test_the_active_nozzle_of_a_dual_nozzle_report_is_the_one_in_state():
    report = _extruder((0, 30), (1, _packed(215, 220)), state=0x12)
    assert _nozzle_keys(normalize_report(report)) == {"nozzle_temper": 215, "nozzle_target_temper": 220}


def test_state_naming_nozzle_zero_picks_entry_zero():
    report = _extruder((0, _packed(40, 50)), (1, _packed(215, 220)), state=0x02)
    assert _nozzle_keys(normalize_report(report)) == {"nozzle_temper": 40, "nozzle_target_temper": 50}


def test_an_active_nozzle_that_is_not_listed_gives_no_nozzle_keys():
    # Falling back to id 0 would report the idle nozzle of a dual-nozzle printer.
    report = _extruder((0, 30), state=0x12)
    assert _nozzle_keys(normalize_report(report)) == {}


def test_two_entries_and_no_state_give_no_nozzle_keys():
    report = _extruder((0, 30), (1, _packed(215, 220)))
    assert _nozzle_keys(normalize_report(report)) == {}


def test_a_single_entry_without_state_is_used():
    report = _extruder((0, _packed(31, 60)))
    assert _nozzle_keys(normalize_report(report)) == {"nozzle_temper": 31, "nozzle_target_temper": 60}


# --- bed, chamber ---------------------------------------------------------------


def test_packed_bed_and_chamber_temperatures_are_unpacked():
    report = {"device": {"bed": {"info": {"temp": _packed(55, 60)}}, "ctc": {"info": {"temp": _packed(38, 45)}}}}
    out = normalize_report(report)
    assert out["bed_temper"] == 55 and out["bed_target_temper"] == 60
    assert out["chamber_temper"] == 38
    assert "chamber_target_temper" not in out


def test_a_packed_top_level_chamber_reading_is_unpacked_and_a_plain_one_is_not():
    assert normalize_report({"chamber_temper": (65 << 16) | 40})["chamber_temper"] == 40
    plain = {"chamber_temper": 40}
    assert normalize_report(plain) is plain
    assert plain == {"chamber_temper": 40}


def test_a_value_the_printer_sent_is_never_overwritten_in_the_same_frame():
    report = {
        "nozzle_temper": 210.5,
        "bed_temper": 61.0,
        "device": {
            "extruder": {"info": [{"id": 0, "temp": _packed(1, 2)}]},
            "bed": {"info": {"temp": _packed(3, 4)}},
        },
    }
    out = normalize_report(report)
    assert out["nozzle_temper"] == 210.5 and out["bed_temper"] == 61.0
    # What it did not send is still filled in.
    assert out["nozzle_target_temper"] == 2 and out["bed_target_temper"] == 4


def test_the_input_is_never_mutated():
    report = {
        "chamber_temper": (65 << 16) | 40,
        "device": {"bed": {"info": {"temp": _packed(55, 60)}}, "extruder": {"info": [{"id": 0, "temp": 30}]}},
    }
    before = copy.deepcopy(report)
    out = normalize_report(report)
    assert out is not report and out != report
    assert report == before


def test_a_report_with_nothing_to_add_is_returned_as_is():
    report = {"gcode_state": "IDLE"}
    assert normalize_report(report) is report


# --- developer_mode ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ({"fun": "3EC18FFF9CFF", "flag3": 0x10}, True),  # fun wins over flag3
        ({"fun": "3EC1AFFF9CFF", "flag3": 0}, False),
        ({"fun": "3EC1AFFF9CFF"}, False),
        ({"fun": "not hex"}, None),
        ({"fun": "not hex", "flag3": 0}, None),  # an unreadable fun does not fall back
        ({"fun": "", "flag3": 0x10}, False),
        ({"fun": "  ", "flag3": 0x10}, False),
        ({"fun": "", "flag3": 0}, True),
        ({"flag3": 0x228F}, True),  # the maintainer's P1P, firmware 01.09.01.00
        ({"flag3": 0x10}, False),
        ({}, None),
        ({"gcode_state": "IDLE"}, None),
        ({"flag3": True}, None),  # a bool is not a bit field
        ({"flag3": False}, None),
    ],
)
def test_developer_mode(report, expected):
    assert developer_mode(report) is expected


# --- hostile shapes -----------------------------------------------------------------

HUGE = 10**40
HOSTILE = [
    None,
    [],
    "text",
    42,
    HUGE,
    -HUGE,
    -1,
    {"device": "text"},
    {"device": []},
    {"device": {"extruder": []}},
    {"device": {"extruder": "x"}},
    {"device": {"extruder": {"info": "x"}}},
    {"device": {"extruder": {"info": [None, 1, "a", [], {"id": "0"}, {"id": True, "temp": 3}]}}},
    {"device": {"extruder": {"state": HUGE, "info": [{"id": 0, "temp": HUGE}]}}},
    {"device": {"extruder": {"state": -HUGE, "info": [{"id": 0, "temp": -1}]}}},
    {"device": {"extruder": {"state": -1, "info": [{"id": 15, "temp": [1]}]}}},
    {"device": {"extruder": {"state": 0x12, "info": [{"id": 1, "temp": {"a": {"b": []}}}]}}},
    {"device": {"bed": {"info": [1, 2]}, "ctc": {"info": {"temp": "hot"}}}},
    {"device": {"bed": {"info": {"temp": -5}}, "ctc": {"info": {"temp": HUGE}}}},
    {"device": {"bed": None, "ctc": 3}},
    {"chamber_temper": HUGE},
    {"chamber_temper": -HUGE},
    {"chamber_temper": "65"},
    {"chamber_temper": True},
    {"fun": HUGE, "flag3": "0x10"},
    {"fun": ["3EC1AFFF9CFF"], "flag3": [1]},
    {"fun": "0x" + "F" * 5000},
    {"fun": "\x00\x01", "flag3": -HUGE},
    {"flag3": HUGE},
    {"flag3": -HUGE},
    {"flag3": 1.5},
]


@pytest.mark.parametrize("report", HOSTILE, ids=lambda r: repr(r)[:40])
def test_hostile_shapes_never_raise(report):
    before = copy.deepcopy(report)
    normalize_report(report)
    result = developer_mode(report)
    assert result in (True, False, None)
    assert report == before
