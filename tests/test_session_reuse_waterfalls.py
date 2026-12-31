"""Transport-spy regression tests for MQTT session reuse and TLS concurrency.

Fails if ``cmd_doctor``, ``execute_print_command(dry_run=True)``, or
``_run_job --confirm`` reverts to redundant TLS handshakes or serializes
independent probes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import threading
from unittest.mock import MagicMock

import pytest

from bambu_cli.commands.doctor import cmd_doctor
from bambu_cli.commands.files import cmd_upload
from bambu_cli.commands.print_cmd import cmd_print
from bambu_cli.constants import EXIT_FILE_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.context import RuntimeContext, Settings, get_current, set_current
from bambu_cli.errors import BambuError
from bambu_cli.job import JobSteps, _run_job
from bambu_cli.printer import BambuPrinter
from bambu_cli.protocols import ftps as ftps_mod
from bambu_cli.protocols import mqtt as mqtt_mod
from bambu_cli.protocols import mqtt_print
from tests.json_contract_base import sliced_3mf_bytes
from tests.test_mqtt_session import _FULL, _PrintBrokerClient

_FP = "a" * 64


class _TransportSpy:
    """Counts TLS transport opens and tracks peak concurrency."""

    def __init__(self, *, barrier: threading.Barrier | None = None) -> None:
        self._lock = threading.Lock()
        self._barrier = barrier
        self.mqtt_opens = 0
        self.ftps_opens = 0
        self.probe_opens = 0
        self.active = 0
        self.max_concurrency = 0

    @property
    def total_opens(self) -> int:
        return self.mqtt_opens + self.ftps_opens + self.probe_opens

    @contextlib.contextmanager
    def track(self, kind: str, *, wait_barrier: bool = False):
        with self._lock:
            if kind == "mqtt":
                self.mqtt_opens += 1
            elif kind == "ftps":
                self.ftps_opens += 1
            elif kind == "probe":
                self.probe_opens += 1
            self.active += 1
            if self.active > self.max_concurrency:
                self.max_concurrency = self.active
        try:
            if wait_barrier and self._barrier is not None:
                self._barrier.wait(timeout=2.0)
            yield
        finally:
            with self._lock:
                self.active -= 1


class _SpyFtp:
    """Minimal FTPS client with configurable peer_fingerprint and nlst/storbinary."""

    def __init__(self, *, peer_fingerprint: str | None = _FP, files: list[str] | None = None) -> None:
        self.peer_fingerprint = peer_fingerprint
        self._files = list(files if files is not None else ["cube.3mf"])
        self._sizes: dict[str, int] = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def nlst(self, _path=None):
        return list(self._files)

    def delete(self, _path):
        pass

    def storbinary(self, command, fp, blocksize=8192, rest=None, callback=None):
        _, _, remote_path = command.partition(" ")
        data = fp.read()
        self._sizes[remote_path] = len(data)
        if callback:
            callback(data)

    def size(self, path):
        return self._sizes.get(path)

    def rename(self, src, dst):
        self._sizes[dst] = self._sizes.pop(src)

    def close(self):
        pass


def _make_ctx(printer: BambuPrinter) -> RuntimeContext:
    settings = Settings(
        printer_ip="192.168.1.9",
        serial="01S",
        cert_fingerprint=_FP,
        printer_model="P1P",
    )
    ctx = RuntimeContext(
        settings=settings,
        config={"printer_ip": "192.168.1.9", "serial": "01S", "access_code": "12345678", "cert_fingerprint": _FP},
        _printer=printer,
    )
    return ctx


def test_doctor_opens_two_concurrent_tls_connections_and_reuses_mqtt_and_ftps_fp(monkeypatch, tmp_path, capsys):
    barrier = threading.Barrier(2)
    spy = _TransportSpy(barrier=barrier)

    def mqtt_factory(_printer, _client_id="", *, reconnect=False):
        with spy.track("mqtt", wait_barrier=True):
            return _PrintBrokerClient(
                status_replies=[{"print": dict(_FULL, hw_ver="P1P", sw_ver="01.05.00.00")}],
                version_reply={
                    "info": {"command": "get_version", "module": [{"name": "ota", "sw_ver": "01.06.00.00"}]}
                },
            )

    def ftps_factory(_printer, timeout=60):
        with spy.track("ftps", wait_barrier=True):
            return _SpyFtp(peer_fingerprint=_FP)

    def probe_spy(*_a, **_k):
        with spy.track("probe"):
            return _FP

    monkeypatch.setattr(mqtt_mod, "create_mqtt_client", mqtt_factory)
    monkeypatch.setattr(mqtt_mod, "probe_cert_fingerprint", probe_spy)
    monkeypatch.setattr(ftps_mod, "_create_raw_ftp", ftps_factory)
    monkeypatch.setattr("bambu_cli.commands.doctor.load_config", lambda: {"printer_ip": "192.168.1.9"})
    monkeypatch.setattr("bambu_cli.commands.doctor._expected_fingerprint", lambda: _FP)

    printer = BambuPrinter(ip="192.168.1.9", serial="01S", access_code="12345678", cert_fingerprint=_FP)
    ctx = _make_ctx(printer)
    cap_file = tmp_path / "caps.json"
    args = argparse.Namespace(json=True, verbose=False, output=str(cap_file), network_timeout=2.0)

    cmd_doctor(args, ctx=ctx)

    assert spy.mqtt_opens == 1
    assert spy.ftps_opens == 1
    assert spy.probe_opens == 0
    assert spy.total_opens == 2
    assert spy.max_concurrency == 2
    assert printer.mqtt_held is False

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["certificate_fingerprint"] == _FP
    assert payload["capabilities"]["firmware"] == "01.06.00.00"


def test_doctor_falls_back_to_probe_when_ftps_fails_and_preserves_mqtt_before_ftps_order(monkeypatch, capsys):
    spy = _TransportSpy()

    def mqtt_factory(_printer, _client_id="", *, reconnect=False):
        with spy.track("mqtt"):
            return _PrintBrokerClient(connect_rc=4)

    def ftps_factory(_printer, timeout=60):
        with spy.track("ftps"):
            raise OSError("FTPS refused")

    def probe_spy(*_a, **_k):
        with spy.track("probe"):
            return _FP

    monkeypatch.setattr(mqtt_mod, "create_mqtt_client", mqtt_factory)
    monkeypatch.setattr(mqtt_mod, "probe_cert_fingerprint", probe_spy)
    monkeypatch.setattr(ftps_mod, "_create_raw_ftp", ftps_factory)
    monkeypatch.setattr("bambu_cli.commands.doctor.load_config", lambda: {"printer_ip": "192.168.1.9"})
    monkeypatch.setattr("bambu_cli.commands.doctor._expected_fingerprint", lambda: None)

    printer = BambuPrinter(ip="192.168.1.9", serial="01S", access_code="12345678")
    ctx = _make_ctx(printer)
    args = argparse.Namespace(json=True, verbose=False, output=None, network_timeout=1.0)

    with pytest.raises(BambuError) as caught:
        cmd_doctor(args, ctx=ctx)

    assert caught.value.exit_code == EXIT_NETWORK_ERROR
    assert printer.mqtt_held is False
    assert spy.probe_opens == 1
    payload = json.loads(capsys.readouterr().out)
    # Deterministic precedence: MQTT error reported before FTPS error.
    assert payload["failed_step"] == "mqtt"
    assert payload["certificate_fingerprint"] == _FP


def test_dry_run_runs_ftps_and_mqtt_concurrently_with_ftps_first_precedence(monkeypatch):
    barrier = threading.Barrier(2)
    spy = _TransportSpy(barrier=barrier)

    def mqtt_factory(_printer, _client_id="", *, reconnect=False):
        with spy.track("mqtt", wait_barrier=True):
            return _PrintBrokerClient(status_replies=[{"print": dict(_FULL)}])

    def ftps_factory(_printer, timeout=60):
        with spy.track("ftps", wait_barrier=True):
            return _SpyFtp(files=["cube.3mf"])

    monkeypatch.setattr(mqtt_mod, "create_mqtt_client", mqtt_factory)
    monkeypatch.setattr(ftps_mod, "_create_raw_ftp", ftps_factory)

    printer = BambuPrinter(ip="192.168.1.9", serial="01S", access_code="12345678", cert_fingerprint=_FP)
    mqtt_print.execute_print_command(printer, "{}", "cube.3mf", dry_run=True)

    assert spy.ftps_opens == 1
    assert spy.mqtt_opens == 1
    assert spy.total_opens == 2
    assert spy.max_concurrency == 2

    # FTPS-first error precedence: missing file wins over MQTT failure.
    monkeypatch.setattr(mqtt_mod, "create_mqtt_client", lambda *_a, **_k: _PrintBrokerClient(connect_rc=4))
    monkeypatch.setattr(ftps_mod, "_create_raw_ftp", lambda *_a, **_k: _SpyFtp(files=[]))
    with pytest.raises(BambuError) as caught:
        mqtt_print.execute_print_command(printer, "{}", "missing.3mf", dry_run=True)
    assert caught.value.exit_code == EXIT_FILE_ERROR


def test_run_job_confirm_reuses_single_mqtt_session_across_upload_and_print(monkeypatch, tmp_path):
    spy = _TransportSpy()

    def mqtt_factory(_printer, _client_id="", *, reconnect=False):
        with spy.track("mqtt"):
            return _PrintBrokerClient(
                status_replies=[{"print": dict(_FULL)}] * 3,
                print_replies=[{"print": {"command": "project_file", "result": "success"}}],
            )

    def ftps_factory(_printer, timeout=60):
        with spy.track("ftps"):
            return _SpyFtp(files=[])

    monkeypatch.setattr(mqtt_mod, "create_mqtt_client", mqtt_factory)
    monkeypatch.setattr(ftps_mod, "_create_raw_ftp", ftps_factory)

    ready = tmp_path / "cube.3mf"
    ready.write_bytes(sliced_3mf_bytes())

    printer = BambuPrinter(ip="192.168.1.9", serial="01S", access_code="12345678", cert_fingerprint=_FP)
    ctx = _make_ctx(printer)
    prev_ctx = get_current()
    set_current(ctx)
    try:
        args = argparse.Namespace(
            cmd="job",
            source=str(ready),
            confirm=True,
            upload_only=False,
            dry_run=False,
            json=False,
            output=None,
            use_ams=False,
            ams_mapping=None,
            timelapse=False,
            skip_bed_leveling=False,
            skip_flow_cali=False,
            plate=None,
        )
        steps = JobSteps(upload=cmd_upload, print_=cmd_print)
        _run_job(ctx, args, steps)
    finally:
        set_current(prev_ctx)

    # 1 reused MQTTS (active-print guard in upload + project_file in print) + 2 FTPS
    # (one-time storage_layout probe + upload_file) = 3 total.
    assert spy.mqtt_opens == 1
    assert spy.ftps_opens == 2
    assert spy.total_opens == 3
    assert printer.mqtt_held is False
