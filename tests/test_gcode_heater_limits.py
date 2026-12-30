"""Raw G-code obeys the same heater ceilings as slice overrides.

Before the 2026-11 audit, ``plate gcode "M104 S2200" --confirm`` went straight
to the printer: the only checks were non-empty and no CR/LF/NUL, while every
slice-time temperature was held to 350 °C nozzle / 150 °C bed.
"""

from __future__ import annotations

import argparse

import pytest

from bambu_cli.commands.gcode import _heater_problem, cmd_gcode
from bambu_cli.constants import EXIT_COMMAND_ERROR
from bambu_cli.errors import BambuError


class _RecordingPrinter:
    simulation_mode = True
    def __init__(self):
        self.sent = []

    def send_command(self, payload):
        self.sent.append(payload)
        return True


class _Ctx:
    def __init__(self):
        self.printer_obj = _RecordingPrinter()

    def printer(self):
        return self.printer_obj


@pytest.mark.parametrize(
    "gcode",
    [
        "M104 S2200",
        "m140 s500",
        "M104S9999",
        "M109 R400",
        "M190 S151",
        "M140 S150.5",
        "M0104 S999",
        "M104.0 S999",
        "M104 S200 ; S999",  # comments are scanned too: conservative by design
        "M104 S2e3",  # exponent: strtod-style parsers read 2000
        "M104 S0x3E8",  # hex: strtod-style parsers read 1000
        "M104 S250T0",
        "M104 S-5",
        "M104 S٩٩٩",  # Arabic-Indic digits
        "M104 T0 S3000",  # a tool number before the temperature
        "M109 T1 R9999",
        "M140 T0 S200",
        "M190 T0 S900",
        "M104 S200 T1 S9999",
        "M141 S70",  # chamber
        "M141 S65.5",
        "M191 S90",
        "M191 R90",
        "m141 s500",
        "M141 T0 S99",
        "M104 B400",  # Marlin autotemp maximum
        "M109 B351",
        "M104 S200 B9999",
        "M104 B2e3",
        "M104 B250T0",
        "M109 B-5",
        "M104 S220 ;S999",
        "M104 S200 ; from 3 then S999",
        "M104 S220 ; Set nozzle ; M104 S999",
        "M140 S60 ; bed ; M141 S70",  # an M word in the comment switches heater
        "G28 ; M104 S999",
        "M141 S40 ; R70",
        "M104 S200 ; B999",
        "M104 S2e3 ; fine",  # the code part is still read strictly
        "M104 S(Set) nozzle 220",
        "M104 (Set nozzle) S2e3",  # parenthesised comments are code
        "M104 S220 ; layer 5 ; then S9999",
        "M104 S220 ; " + "9" * 400 + " S" + "9" * 400,
        "M104 (g) S400",
        "M140 (m) S200",
        "M141 (g) S100",
        "M104 (M106) S400",
        "M104 (G1) S400",
        "M104(g)S400",
        "M104 G S400",
        "M104 M S400",
        "M140 m S200",
        "M104 (S999) S220",
        "M104 S200 (S999)",
        "M104 (S999) M106 S255",
        "(M104 S999) G28",
        "M104 (g S400",
        "M104 ) S400",
        "M104 ((g)) S400",
        "M104 (a) ) S400",
        "M(c)104 S500",
        "M+(c)104 S500",
        "M1(c)04 S500",
        "M104 S5(c)00",
        "(;) M140 S200",
        "M104 (;) S500",
    ],
)
def test_out_of_range_or_unreadable_heater_values_are_refused_before_sending(gcode):
    assert _heater_problem(gcode) is not None
    ctx = _Ctx()
    with pytest.raises(BambuError) as excinfo:
        cmd_gcode(argparse.Namespace(code=gcode, confirm=True, json=False), ctx=ctx)
    assert excinfo.value.exit_code == EXIT_COMMAND_ERROR
    assert ctx.printer_obj.sent == []


@pytest.mark.parametrize(
    "gcode",
    ["M104 S220", "M104 S350", "M190 S60", "M140 S150", "M109 S0", "G28", "M106 S255", "M104 S200 M106 S255", "M141 S40", "M104 T0 S220", "T1"],
)
def test_ordinary_g_code_still_passes(gcode):
    assert _heater_problem(gcode) is None
    ctx = _Ctx()
    cmd_gcode(argparse.Namespace(code=gcode, confirm=True, json=False), ctx=ctx)
    assert len(ctx.printer_obj.sent) == 1


@pytest.mark.parametrize(
    "gcode",
    [
        "M141 S65",
        "M141 S0",
        "M191 S60",
        "M191 R65",
        "M141 B500",  # B is a temperature word on M104/M109 only
        "M190 B500",
        "M140 B500",
        "M104 B350",
        "M109 B250 S200",
        "M104 S220 ; Set nozzle",
        "M104 S220 ; Set nozzle temperature",
        "M140 S60 ; Bed temp, wait",
        "M104 S220;Set nozzle",
        "M104 S220 ;S220",
        "M104 S220 ; S-5",
        "M104 S220 ; S",
        "M104 S220 ; Move S99.x later",  # prose M without a number is not a command
        "M104 S220 ; Set nozzle ; M141 S40",
        "G28 ; S999",
        "M190 S60 ; wait for 180 s",  # prose: a unit after a number is not a temperature word
        "M104 S220 ; takes 400 ms",
        "M140 S60 ; timeout is 300",
        "M104 S200 ; from 3 S 999",
        "M104 S220 ; M106 S999",  # a fan command in the comment
        "M104 S220 ; G1 S999",
        "M106 S255 ; B999",
        "M" + "9" * 400,
        "(init) M104 S220",
        "M104 (set nozzle) S220",
        "M104 (g) S220",
        "M104 S220 ; (unbalanced in semicolon comment",
    ],
)
def test_comments_and_new_words_that_are_fine_pass(gcode):
    assert _heater_problem(gcode) is None
    ctx = _Ctx()
    cmd_gcode(argparse.Namespace(code=gcode, confirm=True, json=False), ctx=ctx)
    assert len(ctx.printer_obj.sent) == 1


def test_chamber_refusal_names_the_heater_and_limit():
    assert _heater_problem("M141 S70") == "Chamber temperature 70 °C is above the 65 °C limit."
    assert _heater_problem("M191 S90") == "Chamber temperature 90 °C is above the 65 °C limit."


def test_unreadable_word_message_ignores_the_comment():
    assert _heater_problem("M104 S2e3 ; note") == "Unreadable nozzle temperature 'S2e3'; write it as a plain number such as S220."
    assert _heater_problem("M104 B2e3") == "Unreadable nozzle temperature 'B2e3'; write it as a plain number such as B220."


def test_over_limit_in_a_comment_reports_the_number():
    assert _heater_problem("M104 S200 ; S999") == "Nozzle temperature 999 °C is above the 350 °C limit."
    assert _heater_problem("M104 B999 ; x") == "Nozzle temperature 999 °C is above the 350 °C limit."


def test_chamber_limit_matches_the_constant():
    from bambu_cli.constants import MAX_CHAMBER_TEMP_C

    assert MAX_CHAMBER_TEMP_C == 65
    assert _heater_problem(f"M141 S{MAX_CHAMBER_TEMP_C}") is None
    assert _heater_problem(f"M141 S{MAX_CHAMBER_TEMP_C + 1}") is not None


def test_non_ascii_gcode_is_still_refused_even_in_a_comment():
    assert _heater_problem("M104 S220 ; caf\u00e9") == "G-code must be plain ASCII."


@pytest.mark.security
@pytest.mark.parametrize(
    ("gcode", "expected_fragment"),
    [
        ("M104 (g) S400", "above the 350 °C limit"),
        ("M140 (m) S200", "above the 150 °C limit"),
        ("M141 (g) S100", "above the 65 °C limit"),
        ("M104 (M106) S400", "above the 350 °C limit"),
        ("M104 (g S400", "Unbalanced parentheses"),
        ("M104 ) S400", "Unbalanced parentheses"),
        ("M104 ((g)) S400", "Nested parentheses"),
    ],
)
def test_gcode_json_refuses_paren_comment_bypass_at_validate_step(capsys, gcode, expected_fragment):
    from bambu_cli.cli import build_parser
    from bambu_cli.context import RuntimeContext

    args = build_parser().parse_args(["gcode", gcode, "--json"])
    with pytest.raises(BambuError) as excinfo:
        cmd_gcode(args, ctx=RuntimeContext())
    assert excinfo.value.exit_code == EXIT_COMMAND_ERROR
    assert excinfo.value.failed_step == "validate"
    assert expected_fragment in str(excinfo.value)
    assert capsys.readouterr().out == ""


@pytest.mark.security
@pytest.mark.parametrize(
    "gcode",
    [
        "M\x0b104 S400",
        "M\x0c104 S400",
        "M\x1b104 S400",
        "M\x7f104 S400",
        "M104 \x0bS400",
        "G28\x1b[2J",
        "G28\x7f",
    ],
)
def test_control_chars_in_gcode_are_refused(gcode):
    assert _heater_problem(gcode) is not None
    ctx = _Ctx()
    with pytest.raises(BambuError) as excinfo:
        cmd_gcode(argparse.Namespace(code=gcode, confirm=True, json=False), ctx=ctx)
    assert excinfo.value.exit_code == EXIT_COMMAND_ERROR
    assert excinfo.value.failed_step == "validate"
    assert ctx.printer_obj.sent == []


def test_tab_in_gcode_remains_allowed():
    assert _heater_problem("M104\tS220") is None
    ctx = _Ctx()
    cmd_gcode(argparse.Namespace(code="M104\tS220", confirm=True, json=False), ctx=ctx)
    assert len(ctx.printer_obj.sent) == 1

