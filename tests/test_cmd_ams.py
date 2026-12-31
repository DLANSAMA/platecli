"""Tests for the `plate ams` command group: status, set, change.

The MQTT payload shapes (``ams_filament_setting``, ``ams_change``) follow the
community protocol documentation; they are pinned here so a change is
deliberate, and verified live on the A1 + AMS Lite.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.errors import BambuError

# --- helpers -------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _instant_poll(monkeypatch):
    """AMS read-back polls sleep between attempts; tests must not wait."""
    from bambu_cli.commands import ams as ams_mod

    monkeypatch.setattr(ams_mod, "AMS_POLL_INTERVAL", 0.0)


def _json(capsys):
    return json.loads(capsys.readouterr().out)


def _printer(snapshot, commands=None):
    """A fake printer: status() returns ``snapshot``, send_command records payloads."""
    sent = commands if commands is not None else []

    class _Printer:
        def status(self, **_kw):
            return snapshot

        def send_command(self, payload, **_kw):
            sent.append(json.loads(payload))
            return True

    return _Printer(), sent


def _obedient(snapshot, commands=None):
    """A fake printer with two full AMS units whose report shows each command's effect."""
    state = {"ams": {"ams": [{"id": str(u), "tray": [{"id": str(t)} for t in range(4)]} for u in range(2)]}, **snapshot}
    sent = commands if commands is not None else []

    class _Printer:
        def status(self, **_kw):
            return state

        def send_command(self, payload, **_kw):
            sent.append(json.loads(payload))
            cmd = sent[-1]["print"]
            if cmd["command"] == "ams_filament_setting":
                state["ams"]["ams"][cmd["ams_id"]]["tray"][cmd["tray_id"]].update(
                    {k: cmd[k] for k in cmd if k.startswith(("tray_", "nozzle_")) and k != "tray_id"}
                )
            elif cmd["command"] == "ams_change_filament":
                state["ams"]["tray_now"] = str(cmd["target"])
            else:
                state["gcode_state"] = "RUNNING"
            return True

    return _Printer(), sent


# --- ams status ----------------------------------------------------------------------------------


def test_ams_status_reuses_the_status_ams_shape(capsys):
    from bambu_cli import commands as commands_mod

    snapshot = {
        "gcode_state": "IDLE",
        "ams": {
            "ams": [
                {
                    "id": "0",
                    "humidity": "5",
                    "temp": "25.0",
                    "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 90}],
                }
            ]
        },
        "vt_tray": {"tray_type": "PETG", "tray_color": "FF0000FF"},
    }
    fake, _ = _printer(snapshot)
    args = MagicMock()
    args.ams_action = "status"
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    # no traceback, no exception; human output mentions the tray
    out = capsys.readouterr().err
    assert "AMS A" in out or "A1" in out or "PETG" in out


def test_ams_status_json_contract(capsys):
    from bambu_cli import commands as commands_mod

    snapshot = {
        "gcode_state": "IDLE",
        "ams": {
            "ams": [
                {
                    "id": "0",
                    "humidity": "5",
                    "temp": "25.0",
                    "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 90}],
                }
            ]
        },
    }
    fake, _ = _printer(snapshot)
    args = MagicMock()
    args.ams_action = "status"
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["status"] == "ok"
    assert payload["command"] == "ams"
    assert payload["ams"]["units"][0]["trays"][0]["type"] == "PLA"


def test_ams_status_handles_printers_without_ams(capsys):
    from bambu_cli import commands as commands_mod

    fake, _ = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "status"
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["status"] == "ok"
    assert payload["ams"] is None


def test_ams_status_json_writes_no_human_table_to_stderr(capsys):
    from bambu_cli import commands as commands_mod

    snapshot = {
        "gcode_state": "IDLE",
        "ams": {
            "ams": [
                {
                    "id": "0",
                    "humidity": "5",
                    "temp": "25.0",
                    "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 90}],
                }
            ]
        },
        "vt_tray": {"tray_type": "PETG", "tray_color": "FF0000FF"},
    }
    fake, _ = _printer(snapshot)
    args = MagicMock()
    args.ams_action = "status"
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert payload["command"] == "ams"
    assert payload["ams"]["units"][0]["trays"][0]["type"] == "PLA"
    assert captured.err == ""


@pytest.mark.parametrize("snapshot", [None, {}])
def test_ams_status_raises_connection_error_when_unreachable(snapshot):
    from bambu_cli.commands.ams import cmd_ams_status
    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.errors import PrinterConnectionError

    fake, _ = _printer(snapshot)
    args = MagicMock()
    args.ams_action = "status"
    args.json = False
    with pytest.raises(PrinterConnectionError) as caught:
        cmd_ams_status(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == EXIT_NETWORK_ERROR
    assert caught.value.failed_step == "mqtt"


@pytest.mark.parametrize(
    "argv",
    [
        ["--sim", "ams", "status", "--json"],
        ["ams", "status", "--sim", "--json"],
    ],
)
def test_ams_status_cli_sim_json_clean_stderr(argv, monkeypatch, capsys):
    from bambu_cli import cli

    monkeypatch.setattr("sys.argv", ["plate", *argv])
    cli.main()
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert payload["command"] == "ams"
    assert "ams" in payload
    assert "AMS " not in captured.err
    assert "External" not in captured.err
    assert "No AMS" not in captured.err


def test_ams_status_cli_unreachable_json_error_envelope(monkeypatch, capsys):
    from bambu_cli import cli
    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.context import RuntimeContext

    fake, _ = _printer(None)
    monkeypatch.setattr("sys.argv", ["plate", "ams", "status", "--sim", "--json"])
    monkeypatch.setattr(RuntimeContext, "printer", lambda self: fake)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == EXIT_NETWORK_ERROR
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["command"] == "ams"
    assert payload["failed_step"] == "mqtt"
    assert payload["exit_code"] == EXIT_NETWORK_ERROR
    assert "AMS " not in captured.err


# --- ams set -------------------------------------------------------------------------------------


def test_ams_set_sends_ams_filament_setting():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 1
    args.tray_type = "pla"
    args.color = "F2F2F2"
    args.nozzle_temp_min = 190
    args.nozzle_temp_max = 240
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))

    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_filament_setting"
    assert cmd["ams_id"] == 0
    assert cmd["tray_id"] == 1
    assert cmd["tray_type"] == "PLA"  # upper-cased
    assert cmd["tray_color"] == "F2F2F2FF"  # padded to RRGGBBAA
    assert cmd["nozzle_temp_min"] == 190
    assert cmd["nozzle_temp_max"] == 240


def test_ams_set_color_normalizes_hash_and_alpha():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 0
    args.tray_type = "PLA"
    args.color = "#ff0000ff"
    args.nozzle_temp_min = None
    args.nozzle_temp_max = None
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert sent[0]["print"]["tray_color"] == "FF0000FF"
    assert "nozzle_temp_min" not in sent[0]["print"]


def test_ams_set_rejects_one_sided_temps():
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 0
    args.tray_type = "PLA"
    args.color = None
    args.nozzle_temp_min = 190
    args.nozzle_temp_max = None
    args.json = False
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


@pytest.mark.parametrize(
    ("temp_min", "temp_max"),
    [
        (-1, 220),
        (190, -10),
        (-20, -10),
        (351, 400),
        (500, 9999),
        (190, 351),
        (250, 200),
        (250, -10),
    ],
)
def test_ams_set_rejects_invalid_or_inverted_nozzle_temps(temp_min, temp_max):
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 0
    args.tray_type = "PLA"
    args.color = None
    args.nozzle_temp_min = temp_min
    args.nozzle_temp_max = temp_max
    args.json = False
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert caught.value.failed_step == "config"
    assert sent == []


@pytest.mark.parametrize(("temp_min", "temp_max"), [(0, 350), (0, 0), (350, 350), (220, 220)])
def test_ams_set_accepts_boundary_and_equal_nozzle_temps(temp_min, temp_max):
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 0
    args.tray_type = "PLA"
    args.color = None
    args.nozzle_temp_min = temp_min
    args.nozzle_temp_max = temp_max
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["nozzle_temp_min"] == temp_min
    assert cmd["nozzle_temp_max"] == temp_max


@pytest.mark.parametrize("unit", [16, 200])
def test_ams_set_rejects_unknown_units(unit):
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = unit
    args.slot = 0
    args.tray_type = "PLA"
    args.color = None
    args.json = False
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


@pytest.mark.parametrize("unit", [128, 135])
def test_ams_set_refuses_ams_ht_units(unit):
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = unit
    args.slot = 0
    args.tray_type = "PLA"
    args.color = None
    args.json = False
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


def test_ams_set_rejects_out_of_range_slot():
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 16
    args.tray_type = "PLA"
    args.color = None
    args.json = False
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


# --- ams change ----------------------------------------------------------------------------------


def test_ams_change_requires_confirm():
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 2
    args.temp = None
    args.confirm = False
    args.json = True
    with patch("bambu_cli.commands.ams.emit_json") as _:
        pass
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


def test_ams_change_sends_ams_change_with_confirm():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "PAUSE"})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 2
    args.temp = 230
    args.confirm = True
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))

    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_change_filament"
    assert cmd["ams_id"] == 0
    assert cmd["target"] == 2  # absolute tray id (unit * 4 + slot)
    assert cmd["slot_id"] == 2
    assert cmd["tar_temp"] == 230
    assert cmd["temper_check"] is False


def test_ams_change_without_temp_uses_the_current_target():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "PAUSE", "nozzle_temper": 140, "nozzle_target_temper": 220})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 0
    args.temp = None
    args.confirm = True
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_change_filament"
    assert cmd["tar_temp"] == 220  # the target, not the 140 the nozzle has cooled to
    assert cmd["curr_temp"] == 140


@pytest.mark.parametrize("temp", [-1, -10, 351, 9999])
@pytest.mark.parametrize("confirm", [True, False])
def test_ams_change_rejects_out_of_range_temp(temp, confirm):
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 0
    args.temp = temp
    args.confirm = confirm
    args.json = False
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert caught.value.failed_step == "config"
    assert sent == []


@pytest.mark.parametrize("temp", [170, 350])
def test_ams_change_accepts_boundary_temps(temp):
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE", "nozzle_temper": 215})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 0
    args.temp = temp
    args.confirm = True
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_change_filament"
    assert cmd["tar_temp"] == temp


def test_ams_change_json_envelope(capsys):
    from bambu_cli import commands as commands_mod

    fake, _ = _obedient({"gcode_state": "PAUSE", "nozzle_target_temper": 220})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 1
    args.temp = None
    args.confirm = True
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["status"] == "ams_tray_changed"
    assert payload["command"] == "ams"
    assert payload["changed"] is True


# --- tray_info_idx + read-back verification ------------------------------------------------------


def test_ams_set_sends_tray_info_idx_when_given():
    """The A1 (01.05.00.00) silently ignores ams_filament_setting without it."""
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 2
    args.tray_type = "PLA"
    args.color = "000000"
    args.tray_info_idx = "GFA01"
    args.nozzle_temp_min = 190
    args.nozzle_temp_max = 240
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    cmd = sent[0]["print"]
    assert cmd["tray_info_idx"] == "GFA01"


def test_ams_set_omits_tray_info_idx_when_not_given():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 0
    args.tray_type = "PLA"
    args.color = None
    args.tray_info_idx = None
    args.nozzle_temp_min = None
    args.nozzle_temp_max = None
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert "tray_info_idx" not in sent[0]["print"]


def test_ams_set_reports_applied_when_report_shows_the_change(capsys):
    """Read-back: the tray record shows the new type -> applied true."""
    from bambu_cli import commands as commands_mod

    # First status call (used by the read-back) reflects the change.
    fake, sent = _printer(
        {
            "gcode_state": "IDLE",
            "ams": {
                "ams": [
                    {
                        "id": "0",
                        "humidity": "5",
                        "temp": "25.0",
                        "tray": [{"id": "2", "tray_type": "PLA", "tray_color": "000000FF", "remain": 100}],
                    }
                ]
            },
        }
    )
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 2
    args.tray_type = "PLA"
    args.color = "000000"
    args.tray_info_idx = "GFA01"
    args.nozzle_temp_min = None
    args.nozzle_temp_max = None
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["status"] == "ams_filament_set"
    assert payload["applied"] is True


def test_ams_set_reports_unapplied_when_report_never_shows_it(capsys):
    from bambu_cli import commands as commands_mod
    from bambu_cli.errors import CommandUnconfirmed

    # Snapshot never shows the change -> sent but unverified.
    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 2
    args.tray_type = "PLA"
    args.color = "000000"
    args.tray_info_idx = "GFA01"
    args.nozzle_temp_min = None
    args.nozzle_temp_max = None
    args.json = True
    with pytest.raises(CommandUnconfirmed) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 6
    assert capsys.readouterr().out == ""  # the envelope is the CLI's to write
    extra = caught.value.extra
    assert (extra["sent"], extra["confirmed"], extra["applied"]) == (True, False, False)
    assert caught.value.next_command == ["ams", "status", "--json"]
    assert extra["set"] is None


def test_ams_change_reports_applied_when_active_tray_moves(capsys):
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient(
        {
            "gcode_state": "PAUSE",
            "nozzle_target_temper": 220,
            "ams": {
                "tray_now": "1",
                "ams": [{"id": "0", "humidity": "5", "temp": "25.0", "tray": [{"id": "2"}]}],
            },
        }
    )
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 2
    args.temp = None
    args.confirm = True
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["changed"] is True
    assert payload["applied"] is True


def test_ams_change_reports_unapplied_when_active_tray_never_moves(capsys):
    from bambu_cli import commands as commands_mod
    from bambu_cli.errors import CommandUnconfirmed

    fake, _ = _printer({"gcode_state": "IDLE", "nozzle_target_temper": 220, "ams": {"ams": [{"id": "0", "tray": [{"id": "1"}]}]}})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 1
    args.temp = None
    args.confirm = True
    args.json = True
    with pytest.raises(CommandUnconfirmed) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 6
    assert capsys.readouterr().out == ""  # the envelope is the CLI's to write
    extra = caught.value.extra
    assert (extra["sent"], extra["confirmed"], extra["applied"]) == (True, False, False)
    assert caught.value.next_command == ["ams", "status", "--json"]
    assert extra["changed"] is None


def test_ams_set_survives_the_no_ack_timeout_and_verifies_by_read_back(capsys):
    """AMS commands carry no MQTT ack: CommandUnconfirmed must not be an error."""
    from bambu_cli import commands as commands_mod
    from bambu_cli.errors import CommandUnconfirmed

    class _NoAckPrinter:
        def send_command(self, payload, **_kw):
            raise CommandUnconfirmed("no ack", extra={"sent": True, "acknowledged": False})

        def status(self, **_kw):
            return {
                "gcode_state": "IDLE",
                "ams": {
                    "ams": [
                        {
                            "id": "0",
                            "humidity": "5",
                            "temp": "25.0",
                            "tray": [{"id": "2", "tray_type": "PLA", "tray_color": "000000FF", "remain": 100}],
                        }
                    ]
                },
            }

    args = MagicMock()
    args.ams_action = "set"
    args.unit = 0
    args.slot = 2
    args.tray_type = "PLA"
    args.color = "000000"
    args.tray_info_idx = "GFA01"
    args.nozzle_temp_min = None
    args.nozzle_temp_max = None
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: _NoAckPrinter()))
    payload = _json(capsys)
    assert payload["status"] == "ams_filament_set"
    assert payload["applied"] is True


# --- ams retry-load (runout recovery) ------------------------------------------------------------


def test_ams_retry_load_requires_confirm():
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "PAUSE"})
    args = MagicMock()
    args.ams_action = "retry-load"
    args.confirm = False
    args.json = True
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


def test_ams_retry_load_sends_ams_control_resume():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "PAUSE"})
    args = MagicMock()
    args.ams_action = "retry-load"
    args.confirm = True
    args.json = False
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_control"
    assert cmd["param"] == "resume"


def test_ams_retry_load_reports_resumed_when_print_restarts(capsys):
    """The live-verified flow: PAUSE -> ams_control resume -> RUNNING."""
    from bambu_cli import commands as commands_mod

    fake, _ = _obedient({"gcode_state": "PAUSE", "mc_percent": 82})
    args = MagicMock()
    args.ams_action = "retry-load"
    args.confirm = True
    args.json = True
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["status"] == "ams_retry_load"
    assert payload["command"] == "ams"
    assert payload["resumed"] is True
    assert payload["applied"] is True


def test_ams_retry_load_reports_unresumed_when_print_never_restarts(capsys):
    from bambu_cli import commands as commands_mod
    from bambu_cli.errors import CommandUnconfirmed

    fake, _ = _printer({"gcode_state": "PAUSE"})
    args = MagicMock()
    args.ams_action = "retry-load"
    args.confirm = True
    args.json = True
    with pytest.raises(CommandUnconfirmed) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 6
    assert capsys.readouterr().out == ""  # the envelope is the CLI's to write
    extra = caught.value.extra
    assert (extra["sent"], extra["confirmed"], extra["applied"]) == (True, False, False)
    assert caught.value.next_command == ["ams", "status", "--json"]
    assert extra["resumed"] is None


def test_ams_retry_load_confirmation_envelope(capsys):
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "PAUSE"})
    args = MagicMock()
    args.ams_action = "retry-load"
    args.confirm = False
    args.json = True
    with pytest.raises(BambuError):
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    payload = _json(capsys)
    assert payload["status"] == "confirmation_required"
    assert payload["resumed"] is False
    assert payload["next_command"] == ["ams", "retry-load", "--confirm", "--json"]


# --- unified tray label & multi-unit flat slot resolution ----------------------------------------


@pytest.mark.parametrize("slot_arg", ["B2", "b2", "5"])
def test_ams_set_multi_unit_label_and_flat_slot(slot_arg, capsys, caplog):
    import logging

    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    snapshot = {
        "gcode_state": "IDLE",
        "ams": {
            "ams": [
                {
                    "id": "1",
                    "humidity": "4",
                    "temp": "25.0",
                    "tray": [{"id": "1", "tray_type": "PETG", "tray_color": "00FF00FF", "remain": 75}],
                }
            ]
        },
    }
    fake, sent = _printer(snapshot)
    args = build_parser().parse_args(["ams", "set", "--slot", slot_arg, "--type", "PETG", "--json"])
    with caplog.at_level(logging.INFO, logger="bambu"):
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))

    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_filament_setting"
    assert cmd["ams_id"] == 1
    assert cmd["tray_id"] == 1
    assert cmd["tray_type"] == "PETG"

    payload = _json(capsys)
    assert payload["status"] == "ams_filament_set"
    assert payload["unit"] == 1
    assert payload["slot"] == 1
    assert payload["applied"] is True
    assert "B2" in caplog.text
    assert "1·2" not in caplog.text


@pytest.mark.parametrize("slot_arg", ["B2", "b2", "5"])
def test_ams_change_multi_unit_label_and_flat_slot(slot_arg, capsys, caplog):
    import logging

    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    snapshot = {
        "gcode_state": "PAUSE",
            "nozzle_target_temper": 220,
        "ams": {
            "tray_now": "4",
            "ams": [{"id": "1", "humidity": "4", "temp": "25.0", "tray": [{"id": "1"}]}],
        },
    }
    fake, sent = _obedient(snapshot)
    args = build_parser().parse_args(["ams", "change", "--slot", slot_arg, "--confirm", "--json"])
    with caplog.at_level(logging.INFO, logger="bambu"):
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))

    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["command"] == "ams_change_filament"
    assert cmd["ams_id"] == 1
    assert cmd["target"] == 5
    assert cmd["slot_id"] == 1

    payload = _json(capsys)
    assert payload["status"] == "ams_tray_changed"
    assert payload["changed"] is True
    assert payload["applied"] is True
    assert "B2" in caplog.text
    assert "1·2" not in caplog.text


def test_ams_change_multi_unit_confirmation_preserves_unit_and_logs_label(capsys, caplog):
    import logging

    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = build_parser().parse_args(["ams", "change", "--slot", "B2", "--json"])
    with caplog.at_level(logging.WARNING, logger="bambu"), pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))

    assert caught.value.exit_code == 5
    assert sent == []
    assert "B2" in caplog.text
    assert "slot 6" not in caplog.text
    payload = _json(capsys)
    assert payload["status"] == "confirmation_required"
    assert payload["next_command"] == ["ams", "change", "--unit", "1", "--slot", "1", "--confirm", "--json"]
    # Re-parsing next_command resolves back to unit 1, local slot 1.
    replayed = build_parser().parse_args(payload["next_command"])
    assert replayed.unit == 1
    assert replayed.slot == "1"


def test_ams_set_accepts_explicit_matching_unit_and_label():
    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    fake, sent = _obedient({"gcode_state": "IDLE"})
    args = build_parser().parse_args(["ams", "set", "--unit", "1", "--slot", "B2", "--type", "PETG"])
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert sent[0]["print"]["ams_id"] == 1
    assert sent[0]["print"]["tray_id"] == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["ams", "set", "--unit", "1", "--slot", "5", "--type", "PETG"],
        ["ams", "set", "--unit", "0", "--slot", "B2", "--type", "PETG"],
        ["ams", "set", "--slot", "E1", "--type", "PETG"],
        ["ams", "set", "--slot", "HT-A", "--type", "PETG"],
        ["ams", "set", "--slot", "128", "--type", "PETG"],
        ["ams", "change", "--unit", "1", "--slot", "5", "--confirm"],
        ["ams", "change", "--unit", "0", "--slot", "B2", "--confirm"],
        ["ams", "change", "--slot", "E1", "--confirm"],
        ["ams", "change", "--slot", "HT-A", "--confirm"],
    ],
)
def test_ams_commands_reject_invalid_conflicting_and_ht_addresses(argv):
    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = build_parser().parse_args(argv)
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 5
    assert sent == []


# --- Wave 5B-2 regressions: partial MQTT deltas & non-finite nozzle temp -------------------------


@pytest.mark.parametrize(
    ("argv", "partial"),
    [
        (
            ["--sim", "ams", "set", "--slot", "2", "--type", "PLA", "--json"],
            {"ams": {"ams": [{"id": "0", "tray": [{"id": "2", "tray_type": "PLA"}]}]}},
        ),
        (
            ["--sim", "ams", "change", "--slot", "2", "--temp", "220", "--confirm", "--json"],
            {"ams": {"tray_now": "1", "ams": [{"id": "0", "tray": [{"id": "2"}]}]}},
        ),
        (
            ["--sim", "ams", "retry-load", "--confirm", "--json"],
            {"gcode_state": "PAUSE", "ams": {}},
        ),
    ],
)
def test_ams_observe_falls_back_to_partial_status_on_incomplete_snapshot(argv, partial, monkeypatch, capsys):
    from bambu_cli import cli
    from bambu_cli.context import RuntimeContext
    from bambu_cli.errors import PrinterStatusIncomplete

    calls = []

    class _PartialPrinter:
        def status(self, *, require_complete=True):
            calls.append(require_complete)
            if require_complete:
                raise PrinterStatusIncomplete("only partial delta received")
            return partial

        def send_command(self, payload, **_kw):
            partial["gcode_state"] = "RUNNING"
            partial["ams"]["tray_now"] = "2"
            return True

    monkeypatch.setattr("sys.argv", ["plate", *argv])
    monkeypatch.setattr(RuntimeContext, "printer", lambda self: _PartialPrinter())
    cli.main()
    payload = _json(capsys)
    assert payload["applied"] is True
    assert False in calls


@pytest.mark.parametrize(
    "argv",
    [
        ["--sim", "ams", "set", "--slot", "2", "--type", "PLA", "--json"],
        ["--sim", "ams", "change", "--slot", "2", "--temp", "220", "--confirm", "--json"],
        ["--sim", "ams", "retry-load", "--confirm", "--json"],
    ],
)
def test_ams_observe_returns_unapplied_when_partial_status_also_incomplete(argv, monkeypatch, capsys):
    from bambu_cli import cli
    from bambu_cli.context import RuntimeContext
    from bambu_cli.errors import PrinterStatusIncomplete

    calls = []

    class _AlwaysIncompletePrinter:
        def status(self, *, require_complete=True):
            calls.append(require_complete)
            raise PrinterStatusIncomplete("no complete or partial status")

        def send_command(self, payload, **_kw):
            return True

    monkeypatch.setattr("sys.argv", ["plate", *argv])
    monkeypatch.setattr(RuntimeContext, "printer", lambda self: _AlwaysIncompletePrinter())
    with pytest.raises(SystemExit) as caught:
        cli.main()
    payload = _json(capsys)
    if "set" not in argv:  # nothing goes out when the printer's state cannot be read
        assert (caught.value.code, payload["sent"], payload["failed_step"]) == (2, False, "mqtt")
    else:
        assert (caught.value.code, payload["sent"], payload["applied"]) == (6, True, False)
    assert True in calls and False in calls


def test_ams_change_infinite_nozzle_temper_reports_210_as_current(capsys):
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "IDLE", "nozzle_temper": float("inf"), "nozzle_target_temper": 230})
    args = MagicMock()
    args.ams_action = "change"
    args.unit = 0
    args.slot = 1
    args.temp = None
    args.confirm = True
    args.json = True

    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))

    assert len(sent) == 1
    cmd = sent[0]["print"]
    assert cmd["curr_temp"] == 210
    assert cmd["tar_temp"] == 230
    payload = _json(capsys)
    assert payload["status"] == "ams_tray_changed"
    assert payload["changed"] is True


def test_ams_observe_fails_fast_on_tls_error():
    from bambu_cli.commands.ams import _observe
    from bambu_cli.errors import PrinterStatusIncomplete, TLSError

    calls = []

    class _TlsFailingPrinter:
        def status(self, *, require_complete=True):
            calls.append(require_complete)
            raise TLSError("pin mismatch", transport="mqtt", reason="pin_mismatch")

    with pytest.raises(TLSError, match="pin mismatch"):
        _observe(_TlsFailingPrinter(), lambda _data: True, attempts=5)
    assert calls == [True]

    fallback_calls = []

    class _IncompleteThenTlsPrinter:
        def status(self, *, require_complete=True):
            fallback_calls.append(require_complete)
            if require_complete:
                raise PrinterStatusIncomplete("delta only")
            raise TLSError("cert verify failed", transport="mqtt", reason="cert_verify_failed")

    with pytest.raises(TLSError, match="cert verify failed"):
        _observe(_IncompleteThenTlsPrinter(), lambda _data: True, attempts=5)
    assert fallback_calls == [True, False]


# --- Wave 16: bool temp rejection & missed branch coverage -----------------------------------------


@pytest.mark.parametrize("bad_temp", [True, False])
def test_ams_validate_nozzle_temp_rejects_bool(bad_temp):
    from bambu_cli.commands.ams import _validate_nozzle_temp
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    with pytest.raises(BambuError) as caught:
        _validate_nozzle_temp(bad_temp, "--temp")
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    assert caught.value.failed_step == "config"


def test_ams_change_and_set_reject_bool_temps():
    from bambu_cli import commands as commands_mod
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    fake, sent = _printer({"gcode_state": "IDLE"})
    change_args = MagicMock(ams_action="change", unit=0, slot=0, temp=True, confirm=True, json=False)
    with pytest.raises(BambuError) as caught_change:
        commands_mod.cmd_ams(change_args, ctx=MagicMock(printer=lambda: fake))
    assert caught_change.value.exit_code == EXIT_COMMAND_ERROR
    assert caught_change.value.failed_step == "config"

    set_args = MagicMock(
        ams_action="set",
        unit=0,
        slot=0,
        tray_type="PLA",
        color=None,
        nozzle_temp_min=True,
        nozzle_temp_max=220,
        json=False,
    )
    with pytest.raises(BambuError) as caught_set:
        commands_mod.cmd_ams(set_args, ctx=MagicMock(printer=lambda: fake))
    assert caught_set.value.exit_code == EXIT_COMMAND_ERROR
    assert caught_set.value.failed_step == "config"
    assert sent == []


def test_ams_set_rejects_non_hex_color():
    from bambu_cli import commands as commands_mod
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock(
        ams_action="set",
        unit=0,
        slot=0,
        tray_type="PLA",
        color="not-hex",
        nozzle_temp_min=None,
        nozzle_temp_max=None,
        json=False,
    )
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    assert caught.value.failed_step == "config"
    assert sent == []


def test_ams_send_command_returning_false_aborts_mqtt_error():
    from bambu_cli import commands as commands_mod
    from bambu_cli.constants import EXIT_NETWORK_ERROR

    class _RejectingPrinter:
        def send_command(self, payload, **_kw):
            return False

        def status(self, **_kw):
            return {"gcode_state": "IDLE"}

    args = MagicMock(
        ams_action="set",
        unit=0,
        slot=0,
        tray_type="PLA",
        color=None,
        nozzle_temp_min=None,
        nozzle_temp_max=None,
        json=False,
    )
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: _RejectingPrinter()))
    assert caught.value.exit_code == EXIT_NETWORK_ERROR
    assert caught.value.failed_step == "mqtt"


def test_ams_unknown_action_aborts():
    from bambu_cli import commands as commands_mod
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    args = MagicMock(ams_action="bogus")
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock())
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    assert caught.value.failed_step == "config"


def test_ams_set_readback_mismatch_returns_unapplied(capsys):
    from bambu_cli import commands as commands_mod
    from bambu_cli.errors import CommandUnconfirmed

    fake, _ = _printer(
        {
            "gcode_state": "IDLE",
            "ams": {
                "ams": [
                    {
                        "id": "0",
                        "humidity": "5",
                        "temp": "25.0",
                        "tray": [{"id": "2", "tray_type": "PETG", "tray_color": "000000FF", "remain": 100}],
                    }
                ]
            },
        }
    )
    args = MagicMock(
        ams_action="set",
        unit=0,
        slot=2,
        tray_type="PLA",
        color="000000",
        tray_info_idx=None,
        nozzle_temp_min=None,
        nozzle_temp_max=None,
        json=True,
    )
    with pytest.raises(CommandUnconfirmed) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 6
    assert capsys.readouterr().out == ""  # the envelope is the CLI's to write
    extra = caught.value.extra
    assert (extra["sent"], extra["confirmed"], extra["applied"]) == (True, False, False)
    assert caught.value.next_command == ["ams", "status", "--json"]
    assert extra["set"] is None


def test_ams_change_requires_confirm_human_mode(caplog):
    import logging

    from bambu_cli import commands as commands_mod
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    fake, sent = _printer({"gcode_state": "IDLE"})
    args = MagicMock(ams_action="change", unit=0, slot=1, temp=None, confirm=False, json=False)
    with (
        patch("bambu_cli.commands.ams.emit_json") as mock_emit,
        caplog.at_level(logging.WARNING, logger="bambu"),
        pytest.raises(BambuError) as caught,
    ):
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    assert sent == []
    mock_emit.assert_not_called()
    assert "--confirm" in caplog.text


def test_ams_retry_load_requires_confirm_human_mode(caplog):
    import logging

    from bambu_cli import commands as commands_mod
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    fake, sent = _printer({"gcode_state": "PAUSE"})
    args = MagicMock(ams_action="retry-load", confirm=False, json=False)
    with (
        patch("bambu_cli.commands.ams.emit_json") as mock_emit,
        caplog.at_level(logging.WARNING, logger="bambu"),
        pytest.raises(BambuError) as caught,
    ):
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    assert sent == []
    mock_emit.assert_not_called()
    assert "--confirm" in caplog.text


# --- never feed cold, and claim only what the report shows ----------------------------------------


def _tray_status(**tray):
    return {
        "gcode_state": "PAUSE",
        "nozzle_temper": 40,
        "nozzle_target_temper": tray.pop("target", 0),
        "ams": {"tray_now": "0", "ams": [{"id": "0", "tray": [{"id": "1", "tray_type": "PETG", **tray}]}]},
    }


def _change(fake, *extra):
    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    args = build_parser().parse_args(["ams", "change", "--slot", "1", "--confirm", *extra])
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))


@pytest.mark.parametrize(
    ("status", "extra", "words"),
    [
        (_tray_status(), [], "pass --temp"),
        (_tray_status(nozzle_temp_min="230", nozzle_temp_max="270", target=210), [], "230-270 °C"),
        (_tray_status(nozzle_temp_min="230", nozzle_temp_max="270"), ["--temp", "210"], "at least 230 °C"),
        (_tray_status(), ["--temp", "100"], "below 170 °C"),
    ],
)
def test_ams_change_refuses_to_feed_cold(status, extra, words):
    fake, sent = _printer(status)
    with pytest.raises(BambuError) as caught:
        _change(fake, *extra)
    assert words in str(caught.value)
    assert caught.value.exit_code == 5
    assert caught.value.extra["changed"] is False
    assert sent == []


def test_ams_change_feeds_at_a_target_inside_the_trays_range():
    fake, sent = _obedient(_tray_status(nozzle_temp_min="230", nozzle_temp_max="270", target=250))
    _change(fake)
    assert sent[0]["print"]["tar_temp"] == 250


@pytest.mark.parametrize(
    ("tray", "applied"),
    [
        ({"tray_type": "PLA", "tray_color": "FF0000FF"}, True),
        ({"tray_type": "PLA", "tray_color": "00FF00FF"}, False),
        ({"tray_type": "PLA", "tray_color": "FF0000FF", "nozzle_temp_min": "190"}, True),
        ({"tray_type": "PLA", "tray_color": "FF0000FF", "nozzle_temp_min": "230"}, False),
    ],
)
def test_ams_set_applied_needs_every_requested_field(tray, applied, capsys):
    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser

    fake, _ = _printer({"gcode_state": "IDLE", "ams": {"ams": [{"id": "0", "tray": [{"id": "0", **tray}]}]}})
    argv = ["ams", "set", "--slot", "0", "--type", "PLA", "--color", "FF0000", "--nozzle-temp-min", "190"]
    argv += ["--nozzle-temp-max", "230", "--json"]
    args, ctx = build_parser().parse_args(argv), MagicMock(printer=lambda: fake)
    if applied:
        commands_mod.cmd_ams(args, ctx=ctx)
        payload = _json(capsys)
        assert payload["applied"] is payload["set"] is True
    else:
        with pytest.raises(BambuError) as caught:
            commands_mod.cmd_ams(args, ctx=ctx)
        assert caught.value.exit_code == 6


def test_ams_change_refuses_when_the_printer_never_reports_the_slot():
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": "PAUSE", "nozzle_target_temper": 220})
    args = MagicMock(ams_action="change", unit=0, slot=1, temp=175, confirm=True, json=False)
    with pytest.raises(BambuError, match="does not report that slot") as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 4
    assert sent == []


def test_ams_change_waits_for_an_ams_block_that_comes_and_goes():
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "PAUSE", "nozzle_target_temper": 220})
    full = fake.status
    reports = [{"gcode_state": "PAUSE"}, {"gcode_state": "PAUSE"}]
    fake.status = lambda **kw: reports.pop() if reports else full(**kw)
    args = MagicMock(ams_action="change", unit=0, slot=1, temp=None, confirm=True, json=False)
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert sent[0]["print"]["tar_temp"] == 220


@pytest.mark.parametrize("while_sending", [True, False])
def test_ctrl_c_after_an_ams_command_went_out_says_sent(while_sending):
    from bambu_cli import commands as commands_mod
    from bambu_cli.errors import CommandUnconfirmed
    from bambu_cli.protocols.mqtt_cmd import _unconfirmed

    polls = []

    class _Interrupted:
        def send_command(self, payload, **_kw):
            if while_sending:
                raise _unconfirmed(5, interrupted=True)
            return True

        def status(self, **_kw):
            polls.append(1)
            if len(polls) == 1:
                return {"gcode_state": "PAUSE"}  # read before sending
            raise KeyboardInterrupt

    args = MagicMock(ams_action="retry-load", confirm=True, json=False)
    with pytest.raises(CommandUnconfirmed) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: _Interrupted()))
    assert caught.value.extra["sent"] is True
    assert caught.value.extra["resumed"] is None
    assert len(polls) == (1 if while_sending else 2)  # Ctrl-C stops, it does not start a new wait


@pytest.mark.parametrize("state", ["RUNNING", "IDLE", "FINISH"])
def test_ams_retry_load_refuses_when_nothing_is_paused(state):
    # A print that is already running must not be reported as resumed by this command.
    from bambu_cli import commands as commands_mod

    fake, sent = _printer({"gcode_state": state})
    args = MagicMock(ams_action="retry-load", confirm=True, json=False)
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert caught.value.exit_code == 4
    assert "not paused" in str(caught.value)
    assert sent == []


@pytest.mark.parametrize("as_json", [True, False])
def test_ams_change_to_the_active_tray_sends_nothing(as_json, capsys):
    from bambu_cli import commands as commands_mod

    fake, sent = _obedient({"gcode_state": "PAUSE", "nozzle_target_temper": 220})
    fake.status()["ams"]["tray_now"] = "1"
    args = MagicMock(ams_action="change", unit=0, slot=1, temp=None, confirm=True, json=as_json)
    commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert sent == []
    if as_json:
        payload = _json(capsys)
        assert (payload["changed"], payload["applied"]) == (False, True)


@pytest.mark.parametrize("action", ["change", "retry-load"])
def test_ams_commands_that_feed_report_an_unreachable_printer_as_such(action):
    from bambu_cli import commands as commands_mod

    fake, sent = _printer(None)
    args = MagicMock(ams_action=action, unit=0, slot=1, temp=220, confirm=True, json=False)
    with pytest.raises(BambuError) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert (caught.value.exit_code, caught.value.failed_step) == (2, "mqtt")
    assert caught.value.extra["sent"] is False
    assert sent == []


def test_ctrl_c_before_ams_change_sends_anything_is_a_plain_interrupt():
    from bambu_cli import commands as commands_mod

    fake, sent = _printer(None)
    reports = iter([{"gcode_state": "PAUSE"}])

    def status(**_kw):
        for report in reports:
            return report
        raise KeyboardInterrupt

    fake.status = status
    args = MagicMock(ams_action="change", unit=0, slot=1, temp=220, confirm=True, json=False)
    with pytest.raises(KeyboardInterrupt):
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert sent == []


def test_an_interrupted_ams_command_suggests_checking_the_same_printer():
    from bambu_cli import commands as commands_mod
    from bambu_cli.cliparse import build_parser
    from bambu_cli.errors import CommandUnconfirmed
    from bambu_cli.protocols.mqtt_cmd import _unconfirmed

    fake, _ = _printer({"gcode_state": "PAUSE"})
    fake.send_command = MagicMock(side_effect=_unconfirmed(5, interrupted=True))
    args = build_parser().parse_args(["--printer", "garage", "ams", "retry-load", "--confirm"])
    with pytest.raises(CommandUnconfirmed) as caught:
        commands_mod.cmd_ams(args, ctx=MagicMock(printer=lambda: fake))
    assert "garage" in caught.value.next_command
