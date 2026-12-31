"""Heater lines are accepted only in the plain form; odd spellings are refused.

The accepted lines below are real: every distinct heater line (and a few
neighbours) from G-code OrcaSlicer wrote for a P1P and an A1.
"""

from __future__ import annotations

import io
import sys

import pytest

from bambu_cli import gcode_limits as gl
from bambu_cli.gcode_limits import file_heater_problem, heater_problem

# Heater lines from real sliced output (P1P and A1), plus the spellings the
# machine profiles use (T before/after S, C/W/H/A/B parameters).
REAL_OK = [
    "M104 S75 ;set extruder temp to turn on the HB fan and prevent filament oozing from nozzle",
    "M140 S65 ;set bed temp",
    "M190 S65 ;wait for bed temp",
    "M190 S65; ensure bed temp",
    "M104 S220 ;set extruder temp",
    "    M109 S220",
    "M109 S250 ;set nozzle to common flush temp",
    "M109 S25 H140",
    "M109 S240 H300",
    "M104 S140",
    "M104 S140 T1",
    "M109 S250 T0",
    "M104 T1 S140",
    "M140 S0 ; turn off bed",
    "M104 S0 ; turn off hotend",
    "M140 S60 ; comment",
    "M190 S60",
    "M141 S40",
    "M191 R40",
    "M109 S200 C0 W30",
    "M190 S60 A1 B1",
    "N12 M104 S220",
    "T0 M104 S220",
    "m104 s220",
    "M 104 S220",
    "M104\tS220",
    "M104S220",
    "M104 S220.5",
    "M109 R0",
]
# Not heater lines at all (must never be refused on account of the loose detection).
NOT_HEATER_OK = [
    "M1002 gcode_claim_action : 14",
    "M1040 S5",
    "M1004 S5",
    "M1041",
    "M73 P0 R10",
    "M73 P1 R4",
    "G29.2 S1",
    "G1 X10.4 Y1 E0.04",
    "G1 X1040 Y1041",
    "M106 S255",
    "M400",
    "M620 S0A",
    "M117 Layer 5 of 10",
    "M118 done",
    "M117 Heating M104 S220 now",
    "M117 Bed M140 S60",
    "M991 S0 P-1 ;end smooth timelapse at safe pos",
    "M971 S6 P0",
    "G92 E0",
    "T1",
]

REFUSED = [
    "M104 G1 S999",
    "M104 M400 S999",
    "M104. S999",
    "M104.1.2 S999",
    "M1 04 S999",
    "M104 S9 99",
    "M10 4 S999",
    "M+104 S200",
    "M0104 S200",
    "M104.0 S200",
    "G28 M104 S200",
    "M104 S200 M106 S255",
    "M104 S200 G1",
    "M104 S200*45",
    "M104 S200 5",
    "M104 5 S200",
    "N5 N6 M104 S200",
    "T0 T1 M104 S200",
    "M104 S200 N5",
    "M104 S200 N00",
    "M104 S200 N0X",
    "M104 S250T0",
    "M104 S2e3",
    "M104 S0x3E8",
    "M104 S",
    "M104 S-5",
    "M104 S220 X1..2",
    "M104 S220 E-",
    "M140 S60 G4 P1000",
    "M(c)104 S200",
    "M104 (c) S200",
    "(init) M104 S220",
    "M104 S200 ; S999",
    "M117 M104 S999",
    "M117 Heating M104 S999",
    "m1 04 s999",
    "M190 S 6 0",
    "N1 T0 M 1 4 0 S50",
]


def test_the_two_nozzle_pre_cooling_line_passes_and_keeps_its_temperature():
    assert heater_problem("M104 T1 S124 N0 ;Multi extruder pre cooling") is None
    assert heater_problem("M104 T1 S999 N0 ;Multi extruder pre cooling") is not None


@pytest.mark.parametrize("gcode", REAL_OK + NOT_HEATER_OK)
def test_plain_and_unrelated_lines_pass(gcode):
    assert heater_problem(gcode) is None


@pytest.mark.parametrize("gcode", REFUSED)
def test_odd_heater_spellings_are_refused(gcode):
    assert heater_problem(gcode)


@pytest.mark.parametrize("gcode", ["G28\nM104 S999", "M104 S220\n", "M104 S220\r", "G28\rM104 S999", "\nM104 S220"])
def test_single_commands_refuse_line_breaks(gcode):
    assert heater_problem(gcode) == "G-code must be a single line."


def _file_problem(tmp_path, data: bytes) -> str | None:
    path = tmp_path / "sample.gcode"
    path.write_bytes(data)
    return file_heater_problem(path)


@pytest.mark.parametrize("gcode", [g for g in REFUSED if ";" not in g])
def test_a_line_refused_alone_is_refused_in_a_file(tmp_path, gcode):
    assert heater_problem(gcode)
    assert _file_problem(tmp_path, f"G28\n{gcode}\nG1 X1\n".encode()) is not None
    assert _file_problem(tmp_path, f"G28\r\n{gcode}\r\nG1 X1\r\n".encode()) is not None


@pytest.mark.parametrize("gcode", REAL_OK + NOT_HEATER_OK)
def test_a_plain_line_is_accepted_in_a_file(tmp_path, gcode):
    assert _file_problem(tmp_path, f"G28\r\n{gcode}\r\nG1 X1\r\n".encode()) is None
    assert _file_problem(tmp_path, f"G28\n{gcode}\nG1 X1\n".encode()) is None


def test_refusal_names_the_over_limit_temperature_when_that_is_also_true():
    assert "above the 350" in (heater_problem("G28 M104 S400") or "")
    assert "one plain M code" in (heater_problem("M104 G1 S999") or "")
    assert "plain" in (heater_problem("M104. S100") or "")


def test_message_text_is_not_a_command_but_over_limit_numbers_in_it_are_refused():
    assert heater_problem("M117 Heating M104 S220 now") is None
    assert "above the 350" in (heater_problem("M117 M104 S999") or "")


def test_prefilter_regexes_find_the_same_loose_set():
    for text in ("M104", "m 104", "M+0104", "M1 04", "M104.", "M104.1.2", "M1.4.0", "M(c)104"[:1] + "104"):
        assert gl._LOOSE_HEATER.search(text) is not None, text
        assert gl._HEATER_CODE.search(text.encode()) is not None, text
        assert gl._HEATER_OR_PAREN.search(text.encode()) is not None, text
    for text in ("M1040", "M1004", "M1002", "M14", "M106", "M10 40", "M0", "G104"):
        assert gl._LOOSE_HEATER.search(text) is None, text
        assert gl._HEATER_CODE.search(text.encode()) is None, text


def test_a_file_with_one_odd_heater_line_among_many_is_refused(tmp_path):
    body = b"G1 X1 Y2 E0.1\n" * 2000 + b"M104 S9 99\n" + b"G1 X1\n" * 100
    problem = _file_problem(tmp_path, body)
    assert problem is not None and "line 2001" in problem


# --- paren handling does a bounded amount of scanning ------------------------


def _count_find_calls(fn):
    calls = 0

    def profile(_frame, event, arg):
        nonlocal calls
        if event == "c_call" and getattr(arg, "__name__", "") in ("find", "index", "count"):
            calls += 1

    sys.setprofile(profile)
    try:
        result = fn()
    finally:
        sys.setprofile(None)
    return result, calls


def test_paren_stripping_scans_once_not_once_per_comment():
    pairs = 20_000
    code = "G1 X1 " + "()" * pairs
    (stripped, comments, error), finds = _count_find_calls(lambda: gl._strip_paren_comments(code))
    assert error is None and len(comments) == pairs
    assert stripped.count(" ") == pairs + 2
    assert finds < 100  # the old loop made several str.find calls per pair


def test_paren_line_extraction_scans_once_not_once_per_comment():
    pairs = 20_000
    line = b"M104 S200 " + b"()" * pairs
    code, finds = _count_find_calls(lambda: gl._extract_paren_line_code(line))
    assert code == line
    assert finds < 100
    line = b"G1 M117 " + b"()" * pairs
    code, finds = _count_find_calls(lambda: gl._extract_paren_line_code(line))
    assert code is None
    assert finds < 100


def test_a_huge_line_of_empty_parentheses_is_refused_not_slow(tmp_path):
    line = b"M104 S200 " + b"()" * 100_000 + b"\n"
    problem = gl._lines_problem(io.BytesIO(line), "big.gcode")
    assert problem is not None and "parentheses" in problem


def test_semicolon_inside_parentheses_does_not_hide_a_heater_command(tmp_path):
    assert _file_problem(tmp_path, b"(;) M140 S60\n") is not None
    assert _file_problem(tmp_path, b"(a;b) M104 S100\n") is not None
    assert _file_problem(tmp_path, b"G1 (a) X1 ; M104 S999\n") is None


def test_a_3mf_inside_a_zip_has_the_same_limits_as_on_its_own(tmp_path, monkeypatch):
    import zipfile

    monkeypatch.setattr(gl, "MAX_GCODE_MEMBER_BYTES", 6_100)
    monkeypatch.setattr(gl, "MAX_GCODE_ARCHIVE_BYTES", 10_000)
    body = b"; filler line\n" * 430  # about 6 KB, stored as is
    inner_path = tmp_path / "inner.3mf"
    with zipfile.ZipFile(inner_path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("Metadata/plate_1.gcode", body)
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_STORED) as zf:
        zf.write(inner_path, "inner.3mf")
    with zipfile.ZipFile(bundle) as zf:
        info = zf.getinfo("inner.3mf")
    # The package is over the per-member G-code limit, and package plus G-code are over the
    # archive limit. Neither matters: on its own the same 3MF is accepted.
    assert len(body) < 6_100 < info.file_size < 10_000 < len(body) + info.file_size
    assert gl.file_heater_problem(inner_path) is None
    assert gl.zip_member_heater_problem(str(bundle), info) is None
    monkeypatch.setattr(gl, "MAX_GCODE_ARCHIVE_BYTES", 6_050)
    problem = gl.zip_member_heater_problem(str(bundle), info)
    assert problem is not None and "size limit" in problem
