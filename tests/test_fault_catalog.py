"""Unit and integration tests for the shared offline fault catalog and inline alert rendering."""

from __future__ import annotations

import contextlib
import io
import json
import types
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.constants import BAMBU_ERROR_FILE_NOT_FOUND, EXIT_FILE_ERROR, EXIT_NETWORK_ERROR, EXIT_PRINTER_ERROR
from bambu_cli.errors import BambuError, PrinterConnectionError, PrinterError
from bambu_cli.fault_catalog import (
    FaultInfo,
    alert_fingerprint,
    decode_hms_entry,
    decode_hms_list,
    decode_print_error,
    decode_report_alerts,
    explain_mqtt_rc,
    format_alert_line,
    format_compact_alert,
    format_mqtt_connect_error,
    format_print_error_hex,
)
from bambu_cli.printer import BambuPrinter

NOW = datetime(2026, 12, 9, 14, 0, 0)


def _printer(**overrides) -> BambuPrinter:
    defaults = {
        "ip": "192.168.1.50",
        "serial": "01S00A000000001",
        "access_code": "12345678",
        "simulation_mode": False,
        "insecure_tls": True,
    }
    defaults.update(overrides)
    return BambuPrinter(**defaults)


# ---------------------------------------------------------------------------
# 1. fault_catalog unit tests: print_error, HMS, MQTT CONNACK, resilience
# ---------------------------------------------------------------------------


class TestFaultCatalogPrintError:
    def test_known_file_not_found_code(self):
        fault = decode_print_error(BAMBU_ERROR_FILE_NOT_FOUND)
        assert fault is not None
        assert fault.known is True
        assert fault.source == "print_error"
        assert fault.code == "0x0500C010"
        assert fault.raw_code == BAMBU_ERROR_FILE_NOT_FOUND
        assert "File not found" in fault.summary
        assert "files" in fault.hint

    def test_known_print_error_from_hex_string_and_int(self):
        fault_int = decode_print_error(0x0500400E)
        fault_str = decode_print_error("0x0500400E")
        assert fault_int is not None and fault_str is not None
        assert fault_int.known is True
        assert fault_int.code == fault_str.code == "0x0500400E"
        assert "Build plate" in fault_int.summary
        assert fault_int.hint

    def test_unknown_print_error_keeps_hex_code(self):
        fault = decode_print_error(0x12345678)
        assert fault is not None
        assert fault.known is False
        assert fault.code == "0x12345678"
        assert "0x12345678" in fault.summary
        assert fault.hint

    @pytest.mark.parametrize("raw", [None, 0, "0", "0x0", "", True, False, "not-a-number", [], {}, 10**40])
    def test_malformed_or_zero_print_error_returns_none_without_raising(self, raw):
        assert decode_print_error(raw) is None

    def test_format_print_error_hex(self):
        assert format_print_error_hex(83935248) == "0x0500C010"
        assert format_print_error_hex("0x000004d2") == "0x000004D2"
        assert format_print_error_hex(True) is None
        assert format_print_error_hex("bad") is None


class TestFaultCatalogHms:
    def test_known_hms_entry_decodes_standard_code_and_severity(self):
        entry = {"attr": 0x07002000, "code": 0x00020001}
        fault = decode_hms_entry(entry)
        assert fault is not None
        assert fault.known is True
        assert fault.source == "hms"
        assert fault.code == "HMS_0700-2000-0002-0001"
        assert fault.severity == "serious"
        assert "AMS slot filament ran out" in fault.summary
        assert fault.hint

    def test_ams_unit_and_slot_normalization_matches_catalog(self):
        # AMS unit 2 (0x0701), slot 3 (0x2002)
        entry = {"attr": 0x07012002, "code": 0x00020002}
        fault = decode_hms_entry(entry)
        assert fault is not None
        assert fault.known is True
        assert fault.code == "HMS_0701-2002-0002-0002"
        assert "AMS failed to feed filament" in fault.summary

    def test_unknown_hms_entry_keeps_formatted_code_and_severity(self):
        entry = {"attr": 0x0C009999, "code": 0x00010099}
        fault = decode_hms_entry(entry)
        assert fault is not None
        assert fault.known is False
        assert fault.code == "HMS_0C00-9999-0001-0099"
        assert fault.severity == "fatal"
        assert "HMS_0C00-9999-0001-0099" in fault.summary
        assert "Toolhead" in fault.summary

    def test_unknown_hms_unknown_module_and_unknown_severity(self):
        entry = {"attr": 0x99991111, "code": 0x00090001}
        fault = decode_hms_entry(entry)
        assert fault is not None
        assert fault.known is False
        assert fault.severity == "unknown"
        assert "HMS_9999-1111-0009-0001" in fault.summary

    def test_hms_list_sorts_by_severity_and_deduplicates(self):
        hms = [
            {"attr": 0x07002000, "code": 0x00040099},  # info
            {"attr": 0x07002000, "code": 0x00020001},  # serious
            {"attr": 0x03000100, "code": 0x00010001},  # fatal
            {"attr": 0x07002000, "code": 0x00020001},  # duplicate
            "not-a-dict",
            {"attr": None, "code": 1},
            {"attr": 0, "code": 0},
        ]
        alerts = decode_hms_list(hms)
        assert [a.severity for a in alerts] == ["fatal", "serious", "info"]
        assert alerts[0].code == "HMS_0300-0100-0001-0001"

    @pytest.mark.parametrize("bad_payload", [None, 42, "oops", {}, [None, 123, {"attr": "x"}]])
    def test_decode_hms_list_and_report_alerts_never_raise(self, bad_payload):
        assert decode_hms_list(bad_payload) == []
        assert decode_report_alerts(bad_payload) == []

    def test_decode_report_alerts_puts_print_error_first(self):
        report = {
            "print_error": 0x0500400E,
            "hms": [
                {"attr": 0x07002000, "code": 0x00020001},
                {"attr": 0x03000100, "code": 0x00010001},
            ],
        }
        alerts = decode_report_alerts(report)
        assert [a.source for a in alerts] == ["print_error", "hms", "hms"]
        assert alerts[0].code == "0x0500400E"
        assert alerts[1].severity == "fatal"
        assert alerts[2].severity == "serious"
        assert alert_fingerprint(report) == (
            ("print_error", "0x0500400E"),
            ("hms", "HMS_0300-0100-0001-0001"),
            ("hms", "HMS_0700-2000-0002-0001"),
        )


class TestFaultCatalogMqttRc:
    @pytest.mark.parametrize(
        ("rc", "expected_snippet"),
        [
            (1, "protocol version"),
            (2, "client identifier"),
            (3, "broker unavailable"),
            (4, "LAN access code"),
            (5, "Not authorized"),
            (134, "LAN access code"),
            (135, "Not authorized"),
            (137, "busy"),
        ],
    )
    def test_known_mqtt_rc_codes(self, rc, expected_snippet):
        reason, hint = explain_mqtt_rc(rc)
        msg = format_mqtt_connect_error(rc)
        assert expected_snippet.lower() in f"{reason} {hint}".lower()
        assert f"rc={rc}" in msg

    def test_paho_reason_code_object_and_unknown_rc(self):
        fake_rc = types.SimpleNamespace(value=5)
        msg = format_mqtt_connect_error(fake_rc)
        assert "Not authorized" in msg
        assert "rc=5" in msg

        unknown_msg = format_mqtt_connect_error(99)
        assert "rc=99" in unknown_msg
        assert "LAN Only Mode" in unknown_msg


class TestFormatHelpers:
    def test_format_alert_line_and_compact(self):
        a1 = FaultInfo(
            code="0x0500400E",
            source="print_error",
            severity="fatal",
            summary="Build plate missing",
            hint="Place the plate.",
            known=True,
        )
        a2 = FaultInfo(
            code="HMS_0700-2000-0002-0001",
            source="hms",
            severity="serious",
            summary="AMS slot filament ran out",
            hint="Load a new spool.",
            known=True,
        )
        assert "[ERROR] 0x0500400E: Build plate missing" in format_alert_line(a1)
        assert "[SERIOUS] HMS_0700-2000-0002-0001: AMS slot filament ran out" in format_alert_line(a2)
        assert format_compact_alert([]) == ""
        assert format_compact_alert([a1]) == "Build plate missing"
        assert format_compact_alert([a1, a2]) == "Build plate missing (+1 more)"


# ---------------------------------------------------------------------------
# 2. mqtt_print integration: known print_error + MQTT refusal
# ---------------------------------------------------------------------------


def test_mqtt_print_translates_known_print_error_and_preserves_metadata():
    from bambu_cli.protocols import mqtt as mqtt_mod

    printer = _printer()
    client = MagicMock()

    def connect(*_a, **_k):
        client.on_connect(client, None, None, 0)

    def loop_start():
        msg = MagicMock()
        msg.payload = json.dumps({"print": {"command": "project_file", "print_error": 0x0500400E}}).encode()
        client.on_message(client, None, msg)

    client.connect.side_effect = connect
    client.loop_start.side_effect = loop_start

    with (
        patch.object(mqtt_mod, "create_mqtt_client", return_value=client),
        patch.object(mqtt_mod, "_mqtt_connect"),
        pytest.raises(BambuError) as exc_info,
    ):
        mqtt_mod.execute_print_command(printer, "{}", "benchy.3mf", dry_run=False, command_timeout=1)

    exc = exc_info.value
    assert exc.exit_code == EXIT_PRINTER_ERROR
    assert "Build plate missing or mismatched" in str(exc)
    assert "build plate" in str(exc).lower()
    payload = exc.to_error_payload("print")
    assert payload["printer_error_code"] == 0x0500400E
    assert payload["printer_error_code_hex"] == "0x0500400E"


def test_mqtt_print_file_not_found_keeps_exit_file_error():
    from bambu_cli.protocols import mqtt as mqtt_mod

    printer = _printer()
    client = MagicMock()
    client.connect.side_effect = lambda *_a, **_k: client.on_connect(client, None, None, 0)

    def loop_start():
        msg = MagicMock()
        msg.payload = json.dumps({"print": {"command": "project_file", "print_error": BAMBU_ERROR_FILE_NOT_FOUND}}).encode()
        client.on_message(client, None, msg)

    client.loop_start.side_effect = loop_start

    with (
        patch.object(mqtt_mod, "create_mqtt_client", return_value=client),
        patch.object(mqtt_mod, "_mqtt_connect"),
        pytest.raises(BambuError) as exc_info,
    ):
        mqtt_mod.execute_print_command(printer, "{}", "missing.3mf", dry_run=False, command_timeout=1)

    exc = exc_info.value
    assert exc.exit_code == EXIT_FILE_ERROR
    assert exc.extra["printer_error_code"] == BAMBU_ERROR_FILE_NOT_FOUND
    assert exc.extra["printer_error_code_hex"] == "0x0500C010"


# ---------------------------------------------------------------------------
# 3. status command: human alert rendering + JSON contract preservation
# ---------------------------------------------------------------------------


def test_cmd_status_renders_alerts_in_human_output():
    from bambu_cli.commands import cmd_status

    status_data = {
        "gcode_state": "PAUSE",
        "mc_percent": 42,
        "layer_num": 10,
        "total_layer_num": 100,
        "mc_remaining_time": 30,
        "gcode_file": "benchy.3mf",
        "bed_temper": 60,
        "bed_target_temper": 60,
        "nozzle_temper": 220,
        "nozzle_target_temper": 220,
        "cooling_fan_speed": 50,
        "wifi_signal": "-45dBm",
        "print_error": 0x0500400D,
        "hms": [{"attr": 0x07002000, "code": 0x00020001}],
    }
    mock_logger = MagicMock()
    args = types.SimpleNamespace(json=False, monitor=False)
    fake_printer = MagicMock()
    fake_printer.status.return_value = status_data
    ctx = MagicMock()
    ctx.printer.return_value = fake_printer

    with patch("bambu_cli.commands.status.logger", mock_logger):
        cmd_status(args, ctx=ctx)

    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any("Alerts:" in line for line in warnings)
    assert any("Toolhead front cover fell off" in line for line in warnings)
    assert any("HMS_0700-2000-0002-0001" in line and "AMS slot filament ran out" in line for line in warnings)


def test_cmd_status_json_includes_decoded_alerts_and_preserves_raw_keys():
    from bambu_cli.commands import cmd_status

    raw_hms = [{"attr": 0x07002000, "code": 0x00020001}]
    status_data = {
        "gcode_state": "FAILED",
        "mc_percent": 15,
        "bed_temper": 60.0,
        "nozzle_temper": 210.0,
        "print_error": 0x0500400E,
        "hms": raw_hms,
    }
    captured = {}
    args = types.SimpleNamespace(json=True, monitor=False)
    fake_printer = MagicMock()
    fake_printer.status.return_value = status_data
    ctx = MagicMock()
    ctx.printer.return_value = fake_printer

    with patch("bambu_cli.commands.status.emit_json", side_effect=lambda p: captured.update(p)):
        cmd_status(args, ctx=ctx)

    # Raw firmware keys preserved on printer
    assert captured["printer"]["print_error"] == 0x0500400E
    assert captured["printer"]["hms"] == raw_hms
    # Decoded alerts added on Status envelope
    assert len(captured["alerts"]) == 2
    assert captured["alerts"][0]["code"] == "0x0500400E"
    assert captured["alerts"][0]["source"] == "print_error"
    assert captured["alerts"][1]["code"] == "HMS_0700-2000-0002-0001"
    assert captured["alerts"][1]["severity"] == "serious"


def test_cmd_status_json_omits_alerts_when_none_active():
    from bambu_cli.commands import cmd_status

    status_data = {
        "gcode_state": "IDLE",
        "mc_percent": 0,
        "bed_temper": 25.0,
        "nozzle_temper": 25.0,
    }
    captured = {}
    args = types.SimpleNamespace(json=True, monitor=False)
    fake_printer = MagicMock()
    fake_printer.status.return_value = status_data
    ctx = MagicMock()
    ctx.printer.return_value = fake_printer

    with patch("bambu_cli.commands.status.emit_json", side_effect=lambda p: captured.update(p)):
        cmd_status(args, ctx=ctx)

    assert "alerts" not in captured


# ---------------------------------------------------------------------------
# 4. mqtt_monitor: alert change detection, inline alerts, NDJSON, rc refusal
# ---------------------------------------------------------------------------


def test_monitor_status_emits_ndjson_update_when_hms_changes_without_state_or_pct_change():
    from bambu_cli.protocols import mqtt as mqtt_mod

    printer = _printer()
    client = MagicMock()

    userdata = {}

    def loop_start():
        client.on_connect(client, userdata, None, 0)
        for payload in (
            {"print": {"gcode_state": "RUNNING", "mc_percent": 50}},
            # Same state & percent, new HMS alert -> must emit update!
            {"print": {"gcode_state": "RUNNING", "mc_percent": 50, "hms": [{"attr": 0x07002000, "code": 0x00020001}]}},
            # Terminal state
            {"print": {"gcode_state": "FAILED", "mc_percent": 50, "print_error": 0x0500400D}},
        ):
            msg = MagicMock()
            msg.payload = json.dumps(payload).encode()
            client.on_message(client, userdata, msg)

    client.loop_start.side_effect = loop_start
    args = types.SimpleNamespace(json=True, monitor=True)
    buf = io.StringIO()
    with (
        patch.object(mqtt_mod, "create_mqtt_client", return_value=client),
        patch.object(mqtt_mod, "_mqtt_connect"),
        contextlib.redirect_stdout(buf),
        pytest.raises(PrinterError) as caught,
    ):
        mqtt_mod.monitor_status(args, printer)
    assert caught.value.extra["gcode_state"] == "FAILED"

    events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    # 1: RUNNING 50% (no alerts)
    # 2: RUNNING 50% (HMS alert appeared)
    # 3: FAILED 50% update (print_error + HMS)
    # 4: FAILED 50% terminal (print_error + HMS)
    assert len(events) == 4
    assert "alerts" not in events[0]
    assert events[1]["event"] == "update"
    assert events[1]["gcode_state"] == "RUNNING"
    assert events[1]["mc_percent"] == 50
    assert events[1]["alerts"][0]["code"] == "HMS_0700-2000-0002-0001"
    assert events[3]["event"] == "terminal"
    assert events[3]["alerts"][0]["code"] == "0x0500400D"


def test_monitor_status_human_mode_prints_inline_alerts_and_translates_refusal():
    from bambu_cli.protocols import mqtt as mqtt_mod

    printer = _printer()
    client = MagicMock()
    mock_logger = MagicMock()

    userdata = {}

    def loop_start():
        client.on_connect(client, userdata, None, 0)
        for payload in (
            {"print": {"gcode_state": "RUNNING", "mc_percent": 20}},
            {"print": {"gcode_state": "RUNNING", "mc_percent": 20, "hms": [{"attr": 0x07002000, "code": 0x00020002}]}},
            {"print": {"gcode_state": "FINISH", "mc_percent": 100}},
        ):
            msg = MagicMock()
            msg.payload = json.dumps(payload).encode()
            client.on_message(client, userdata, msg)

    client.loop_start.side_effect = loop_start
    args = types.SimpleNamespace(json=False, monitor=True)

    with (
        patch.object(mqtt_mod, "create_mqtt_client", return_value=client),
        patch.object(mqtt_mod, "_mqtt_connect"),
        patch("bambu_cli.protocols.mqtt_monitor.logger", mock_logger),
        patch("bambu_cli.protocols.mqtt_monitor.sys.stdout.isatty", return_value=False),
    ):
        mqtt_mod.monitor_status(args, printer)

    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any("HMS_0700-2000-0002-0002" in line and "AMS failed to feed filament" in line for line in warnings)

    # Broker refusal rc=5 raises translated PrinterConnectionError
    client2 = MagicMock()
    client2.loop_start.side_effect = lambda: client2.on_connect(client2, None, None, 5)
    mock_logger2 = MagicMock()
    with (
        patch.object(mqtt_mod, "create_mqtt_client", return_value=client2),
        patch.object(mqtt_mod, "_mqtt_connect"),
        patch("bambu_cli.protocols.mqtt_monitor.logger", mock_logger2),
        pytest.raises(PrinterConnectionError) as exc_info,
    ):
        mqtt_mod.monitor_status(args, printer)

    assert exc_info.value.exit_code == EXIT_NETWORK_ERROR
    assert "Not authorized" in str(exc_info.value)
    assert "rc=5" in str(exc_info.value)
    assert any("Not authorized" in call.args[0] for call in mock_logger2.error.call_args_list)


def test_mqtt_session_logs_translated_rc_on_refusal():
    from bambu_cli.protocols.mqtt_session import MqttSession

    printer = _printer()
    client = MagicMock()
    client.loop_start.side_effect = lambda: client.on_connect(client, None, None, 4)
    mock_logger = MagicMock()

    session = MqttSession(printer, client_factory=lambda _p: client)
    with (
        patch.object(session, "_connect"),
        patch("bambu_cli.protocols.mqtt_session.logger", mock_logger),
    ):
        ok = session.ensure_connected(0.2)

    session.close()
    assert ok is False
    mock_logger.error.assert_called_once()
    msg = mock_logger.error.call_args[0][0]
    assert "rc=4" in msg
    assert "LAN access code" in msg


# ---------------------------------------------------------------------------
# 5. TUI job_view: FAILED & PAUSE decoded alerts within 3-line JobHero budget
# ---------------------------------------------------------------------------


class TestTuiJobViewAlerts:
    def test_failed_shows_decoded_print_error_instead_of_screen_placeholder(self):
        from bambu_cli.tui.services import StatusSnapshot, job_view

        snap = StatusSnapshot(
            ok=True,
            raw={
                "gcode_state": "FAILED",
                "mc_percent": 63,
                "layer_num": 50,
                "total_layer_num": 100,
                "print_error": 0x0500400E,
            },
        )
        view = job_view(snap, NOW)
        assert len(view.lines) <= 3
        assert view.lines[0] == "This print failed"
        assert view.lines[1] == "Layer 50 of 100"
        assert "Build plate missing or mismatched" in view.lines[2]
        assert "The printer's screen says why" not in " ".join(view.lines)

    def test_failed_multiple_alerts_shows_compact_count_suffix(self):
        from bambu_cli.tui.services import StatusSnapshot, job_view

        snap = StatusSnapshot(
            ok=True,
            raw={
                "gcode_state": "FAILED",
                "mc_percent": 40,
                "layer_num": 20,
                "total_layer_num": 80,
                "hms": [
                    {"attr": 0x07002000, "code": 0x00020001},  # serious
                    {"attr": 0x03000100, "code": 0x00010001},  # fatal -> highest severity
                ],
            },
        )
        view = job_view(snap, NOW)
        assert len(view.lines) == 3
        assert view.lines[2] == "Heatbed temperature is abnormal (+1 more)"

    def test_failed_without_layer_includes_hint_within_three_lines(self):
        from bambu_cli.tui.services import StatusSnapshot, job_view

        snap = StatusSnapshot(
            ok=True,
            raw={
                "gcode_state": "FAILED",
                "mc_percent": 10,
                "print_error": 0x0500400D,
            },
        )
        view = job_view(snap, NOW)
        assert len(view.lines) == 3
        assert view.lines[0] == "This print failed"
        assert view.lines[1] == "Toolhead front cover fell off"
        assert "front cover" in view.lines[2].lower()

    def test_pause_with_hms_alert_shows_decoded_fault(self):
        from bambu_cli.tui.services import StatusSnapshot, job_view

        snap = StatusSnapshot(
            ok=True,
            raw={
                "gcode_state": "PAUSE",
                "mc_percent": 55,
                "mc_remaining_time": 30,
                "layer_num": 12,
                "total_layer_num": 100,
                "hms": [{"attr": 0x07002000, "code": 0x00020001}],
            },
        )
        view = job_view(snap, NOW)
        assert len(view.lines) == 3
        assert view.lines[0].startswith("Paused")
        assert view.lines[1] == "Layer 12 of 100"
        assert view.lines[2] == "AMS slot filament ran out"
