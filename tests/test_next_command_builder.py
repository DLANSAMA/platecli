"""Tests for the shared ``next_command`` builder across CLI handlers."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import zipfile
from unittest.mock import MagicMock

import pytest

from bambu_cli import cli
from bambu_cli.argutils import build_next_command, explicit_printer_from_args
from bambu_cli.cliparse import build_parser
from bambu_cli.commands.gcode import cmd_gcode
from bambu_cli.commands.print_cmd import _local_path_error, cmd_print
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.context import RuntimeContext, set_current
from bambu_cli.errors import BambuError, CommandUnconfirmed
from bambu_cli.job import JobSteps, _run_job
from bambu_cli.protocols.mqtt_cmd import _unconfirmed
from bambu_cli.protocols.mqtt_print import _abort_unconfirmed


def _run_cli_json(argv: list[str], monkeypatch, capsys) -> tuple[int, dict]:
    """Invoke ``cli.main()`` with ``argv`` and return ``(exit_code, parsed_json)``."""
    monkeypatch.setattr(sys, "argv", ["plate", *argv])
    exit_code = 0
    try:
        cli.main()
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    out = capsys.readouterr().out.strip()
    assert out, f"expected JSON output on stdout for argv={argv}"
    return exit_code, json.loads(out)


class TestBuildNextCommandUnit:
    def test_omits_printer_when_not_explicit(self):
        args = argparse.Namespace(json=True)
        ctx = RuntimeContext(printer_name="home", printer_explicit=False)
        assert build_next_command(["pause", "--confirm", "--json"], args=args, ctx=ctx) == [
            "pause",
            "--confirm",
            "--json",
        ]

    def test_prepends_printer_from_args(self):
        args = argparse.Namespace(printer="office", json=True)
        ctx = RuntimeContext(printer_name="home", printer_explicit=False)
        assert build_next_command(["pause", "--confirm", "--json"], args=args, ctx=ctx) == [
            "--printer",
            "office",
            "pause",
            "--confirm",
            "--json",
        ]

    def test_falls_back_to_explicit_context_printer(self):
        ctx = RuntimeContext(printer_name="office", printer_explicit=True)
        assert build_next_command(["status", "--json"], ctx=ctx) == [
            "--printer",
            "office",
            "status",
            "--json",
        ]

    def test_explicit_printer_kwarg_takes_precedence(self):
        args = argparse.Namespace(printer="office")
        ctx = RuntimeContext(printer_name="home", printer_explicit=True)
        assert build_next_command(["status", "--json"], args=args, ctx=ctx, printer="lab") == [
            "--printer",
            "lab",
            "status",
            "--json",
        ]

    def test_idempotent_when_already_prefixed(self):
        args = argparse.Namespace(printer="office")
        tokens = ["--printer", "office", "status", "--json"]
        assert build_next_command(tokens, args=args) == tokens

    def test_ignores_magicmock_context(self):
        args = argparse.Namespace(json=True)
        assert build_next_command(["pause", "--confirm", "--json"], args=args, ctx=MagicMock()) == [
            "pause",
            "--confirm",
            "--json",
        ]

    def test_explicit_printer_from_args_strips_whitespace(self):
        assert explicit_printer_from_args(argparse.Namespace(printer="  office  ")) == "office"
        assert explicit_printer_from_args(argparse.Namespace(printer="   ")) is None
        assert explicit_printer_from_args(None) is None


class TestSimConfirmationNextCommands:
    def test_ams_change_preserves_unit_and_temp_without_printer(self, monkeypatch, capsys):
        code, payload = _run_cli_json(
            ["--sim", "ams", "change", "--unit", "1", "--slot", "2", "--temp", "220", "--json"],
            monkeypatch,
            capsys,
        )
        assert code == EXIT_COMMAND_ERROR
        assert payload["next_command"] == [
            "ams",
            "change",
            "--unit",
            "1",
            "--slot",
            "2",
            "--temp",
            "220",
            "--confirm",
            "--json",
        ]

    def test_ams_change_preserves_printer_unit_and_temp(self, monkeypatch, capsys):
        code, payload = _run_cli_json(
            [
                "--sim",
                "--printer",
                "office",
                "ams",
                "change",
                "--unit",
                "1",
                "--slot",
                "2",
                "--temp",
                "220",
                "--json",
            ],
            monkeypatch,
            capsys,
        )
        assert code == EXIT_COMMAND_ERROR
        assert payload["next_command"] == [
            "--printer",
            "office",
            "ams",
            "change",
            "--unit",
            "1",
            "--slot",
            "2",
            "--temp",
            "220",
            "--confirm",
            "--json",
        ]

    def test_ams_change_omits_default_unit_and_unset_temp(self, monkeypatch, capsys):
        code, payload = _run_cli_json(
            ["--sim", "ams", "change", "--slot", "2", "--json"],
            monkeypatch,
            capsys,
        )
        assert code == EXIT_COMMAND_ERROR
        assert payload["next_command"] == ["ams", "change", "--slot", "2", "--confirm", "--json"]

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (
                ["--sim", "--printer", "office", "pause", "--json"],
                ["--printer", "office", "pause", "--confirm", "--json"],
            ),
            (
                ["--sim", "--printer", "office", "resume", "--json"],
                ["--printer", "office", "resume", "--confirm", "--json"],
            ),
            (
                ["--sim", "--printer", "office", "stop", "--json"],
                ["--printer", "office", "stop", "--confirm", "--json"],
            ),
            (
                ["--sim", "--printer", "office", "delete", "model.gcode.3mf", "--json"],
                ["--printer", "office", "delete", "model.gcode.3mf", "--confirm", "--json"],
            ),
            (
                ["--sim", "--printer", "office", "gcode", "M104 S200", "--json"],
                ["--printer", "office", "gcode", "M104 S200", "--confirm", "--json"],
            ),
            (
                [
                    "--sim",
                    "--printer",
                    "office",
                    "print",
                    "model.gcode.3mf",
                    "--use-ams",
                    "--ams-mapping",
                    "1,2",
                    "--plate",
                    "2",
                    "--timelapse",
                    "--skip-bed-leveling",
                    "--skip-flow-cali",
                    "--json",
                ],
                [
                    "--printer",
                    "office",
                    "print",
                    "model.gcode.3mf",
                    "--confirm",
                    "--json",
                    "--use-ams",
                    "--ams-mapping",
                    "1,2",
                    "--timelapse",
                    "--skip-bed-leveling",
                    "--skip-flow-cali",
                    "--plate",
                    "2",
                ],
            ),
            (
                ["--sim", "--printer", "office", "ams", "retry-load", "--json"],
                ["--printer", "office", "ams", "retry-load", "--confirm", "--json"],
            ),
        ],
    )
    def test_confirmation_gates_preserve_printer(self, argv, expected, monkeypatch, capsys):
        code, payload = _run_cli_json(argv, monkeypatch, capsys)
        assert code == EXIT_COMMAND_ERROR
        assert payload["next_command"] == expected

    def test_default_printer_run_does_not_leak_from_previous_sim_printer(self, monkeypatch, capsys):
        _run_cli_json(["--sim", "--printer", "office", "pause", "--json"], monkeypatch, capsys)
        code, payload = _run_cli_json(["--sim", "pause", "--json"], monkeypatch, capsys)
        assert code == EXIT_COMMAND_ERROR
        assert payload["next_command"] == ["pause", "--confirm", "--json"]


class TestJobAndPrintHelpers:
    @staticmethod
    def _write_sliced_3mf(path):
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "G28\n")

    def test_job_upload_only_carries_printer_in_json_and_hint(self, tmp_path, capsys, caplog):
        model = tmp_path / "model.3mf"
        self._write_sliced_3mf(model)
        args = build_parser().parse_args(["--printer", "office", "job", str(model), "--upload-only", "--json"])
        steps = JobSteps(upload=lambda _a: "model.3mf")
        with caplog.at_level(logging.INFO, logger="bambu"):
            _run_job(RuntimeContext.for_request(args), args, steps=steps)
        payload = json.loads(capsys.readouterr().out)
        assert payload["next_command"] == ["--printer", "office", "print", "model.3mf", "--confirm", "--json"]
        assert any("plate --printer office print model.3mf --confirm" in rec.getMessage() for rec in caplog.records)

    def test_job_print_failure_recovery_carries_printer(self, tmp_path, capsys):
        model = tmp_path / "model.3mf"
        self._write_sliced_3mf(model)
        args = build_parser().parse_args(["--printer", "office", "job", str(model), "--confirm", "--json"])
        seen_print_args = []

        def _failing_print(print_args):
            seen_print_args.append(print_args)
            raise BambuError("not acknowledged", exit_code=EXIT_NETWORK_ERROR, failed_step="print")

        steps = JobSteps(upload=lambda _a: "model.3mf", print_=_failing_print)
        with pytest.raises(BambuError):
            _run_job(RuntimeContext.for_request(args), args, steps=steps)
        payload = json.loads(capsys.readouterr().out)
        assert payload["next_command"] == ["--printer", "office", "status", "--json"]
        assert seen_print_args[0].printer == "office"

    def test_print_local_path_error_preserves_printer(self):
        args = build_parser().parse_args(["--printer", "office", "print", "tests/fixtures/cube.stl"])
        with pytest.raises(BambuError) as caught:
            cmd_print(args)
        assert caught.value.next_command == ["--printer", "office", "job", "tests/fixtures/cube.stl", "--confirm"]
        assert "plate --printer office job tests/fixtures/cube.stl --confirm" in str(caught.value)

        msg, tokens = _local_path_error("out/cube.gcode.3mf", args=args)
        assert tokens == ["--printer", "office", "upload", "out/cube.gcode.3mf"]
        assert "plate --printer office upload out/cube.gcode.3mf" in msg
        assert "plate --printer office print <name> --confirm" in msg


class TestRecoveryPaths:
    def test_mqtt_unconfirmed_print_preserves_explicit_printer(self):
        set_current(RuntimeContext(printer_name="office", printer_explicit=True))
        with pytest.raises(BambuError) as caught:
            _abort_unconfirmed("model.3mf", "within 10s", EXIT_NETWORK_ERROR)
        assert caught.value.next_command == ["--printer", "office", "status", "--json"]
        assert "plate --printer office status" in str(caught.value)

    def test_mqtt_unconfirmed_print_omits_default_config_printer(self):
        set_current(RuntimeContext(printer_name="home", printer_explicit=False))
        with pytest.raises(BambuError) as caught:
            _abort_unconfirmed("model.3mf", "within 10s", EXIT_NETWORK_ERROR)
        assert caught.value.next_command == ["status", "--json"]
        assert "check `plate status` before printing again." in str(caught.value)

    def test_mqtt_unconfirmed_gcode_preserves_explicit_printer(self):
        set_current(RuntimeContext(printer_name="office", printer_explicit=True))
        err = _unconfirmed(10)
        assert isinstance(err, CommandUnconfirmed)
        assert err.next_command == ["--printer", "office", "status", "--json"]
        assert "plate --printer office status" in str(err)

    def test_cmd_gcode_unconfirmed_preserves_printer_from_args(self):
        args = build_parser().parse_args(["--printer", "office", "gcode", "M104 S200", "--confirm", "--json"])
        ctx = RuntimeContext()
        fake_printer = MagicMock()
        fake_printer.send_command.side_effect = CommandUnconfirmed("sent", next_command=None)
        ctx._printer = fake_printer
        with pytest.raises(CommandUnconfirmed) as caught:
            cmd_gcode(args, ctx=ctx)
        assert caught.value.next_command == ["--printer", "office", "status", "--json"]

    def test_slice_keep_unstable_preserves_printer(self, tmp_path, monkeypatch, caplog):
        from tests.test_slice_orientation import inverted_pyramid, write_model

        # Reuse the real slicer error path with a fake OrcaSlicer invocation.
        model = write_model(tmp_path / "pyr.stl", inverted_pyramid())
        orca = tmp_path / "orca"
        orca.write_text("#!/bin/sh\nexit 0\n")
        orca.chmod(0o755)
        profiles = tmp_path / "profiles"
        (profiles / "machine").mkdir(parents=True)
        (profiles / "process").mkdir(parents=True)
        (profiles / "filament").mkdir(parents=True)
        (profiles / "machine" / "Bambu Lab P1P 0.4 nozzle.json").write_text('{"name":"Bambu Lab P1P 0.4 nozzle"}')
        (profiles / "process" / "0.20mm Standard @BBL P1P.json").write_text('{"name":"0.20mm Standard @BBL P1P"}')
        (profiles / "filament" / "Bambu PLA Basic @BBL P1P.json").write_text('{"name":"Bambu PLA Basic @BBL P1P"}')

        ctx = RuntimeContext()
        ctx.settings.orca_slicer = str(orca)
        ctx.settings.profiles_dir = str(profiles)
        ctx.settings.printer_model = "P1P"
        ctx.settings.nozzle_size = "0.4"
        set_current(ctx)

        from bambu_cli.slicer.cmd import cmd_slice

        args = build_parser().parse_args(["--printer", "office", "slice", model, "--orient", "keep"])
        with caplog.at_level(logging.INFO, logger="bambu"), pytest.raises(BambuError) as caught:
            cmd_slice(args)
        assert caught.value.next_command == ["--printer", "office", "slice", model, "--orient", "auto"]
        assert any("plate --printer office slice pyr.stl --orient auto" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (
            ["--printer", "office", "pause", "--confirm", "--json"],
            {"cmd": "pause", "printer": "office", "confirm": True, "json": True},
        ),
        (
            ["pause", "--confirm", "--json"],
            {"cmd": "pause", "confirm": True, "json": True},
        ),
        (
            ["--printer", "office", "resume", "--confirm", "--json"],
            {"cmd": "resume", "printer": "office", "confirm": True, "json": True},
        ),
        (
            ["--printer", "office", "stop", "--confirm", "--json"],
            {"cmd": "stop", "printer": "office", "confirm": True, "json": True},
        ),
        (
            ["--printer", "office", "delete", "model.gcode.3mf", "--confirm", "--json"],
            {"cmd": "delete", "printer": "office", "file": "model.gcode.3mf", "confirm": True, "json": True},
        ),
        (
            ["--printer", "office", "gcode", "M104 S200", "--confirm", "--json"],
            {"cmd": "gcode", "printer": "office", "code": "M104 S200", "confirm": True, "json": True},
        ),
        (
            [
                "--printer",
                "office",
                "ams",
                "change",
                "--unit",
                "1",
                "--slot",
                "2",
                "--temp",
                "220",
                "--confirm",
                "--json",
            ],
            {
                "cmd": "ams",
                "ams_action": "change",
                "printer": "office",
                "unit": 1,
                "slot": 2,
                "temp": 220,
                "confirm": True,
                "json": True,
            },
        ),
        (
            ["ams", "change", "--unit", "1", "--slot", "2", "--temp", "220", "--confirm", "--json"],
            {"cmd": "ams", "ams_action": "change", "unit": 1, "slot": 2, "temp": 220, "confirm": True, "json": True},
        ),
        (
            ["--printer", "office", "ams", "retry-load", "--confirm", "--json"],
            {"cmd": "ams", "ams_action": "retry-load", "printer": "office", "confirm": True, "json": True},
        ),
        (
            [
                "--printer",
                "office",
                "print",
                "model.gcode.3mf",
                "--confirm",
                "--json",
                "--use-ams",
                "--ams-mapping",
                "0,1",
                "--timelapse",
                "--skip-bed-leveling",
                "--skip-flow-cali",
                "--plate",
                "2",
            ],
            {
                "cmd": "print",
                "printer": "office",
                "file": "model.gcode.3mf",
                "confirm": True,
                "json": True,
                "use_ams": True,
                "ams_mapping": "0,1",
                "timelapse": True,
                "skip_bed_leveling": True,
                "skip_flow_cali": True,
                "plate": 2,
            },
        ),
        (
            ["--printer", "office", "status", "--json"],
            {"cmd": "status", "printer": "office", "json": True},
        ),
        (
            ["--printer", "office", "slice", "pyr.stl", "--orient", "auto"],
            {"cmd": "slice", "printer": "office", "file": "pyr.stl", "orient": "auto"},
        ),
        (
            ["--printer", "office", "upload", "out/cube.gcode.3mf"],
            {"cmd": "upload", "printer": "office", "file": "out/cube.gcode.3mf"},
        ),
        (
            ["--printer", "office", "job", "tests/fixtures/cube.stl", "--confirm"],
            {"cmd": "job", "printer": "office", "source": "tests/fixtures/cube.stl", "confirm": True},
        ),
    ],
)
def test_emitted_next_command_parser_round_trip(tokens, expected):
    parsed = build_parser().parse_args(tokens)
    for attr, value in expected.items():
        assert getattr(parsed, attr) == value
    if "printer" not in expected:
        assert not hasattr(parsed, "printer")
