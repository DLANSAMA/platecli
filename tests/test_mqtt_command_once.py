"""A printer command is published at most once, whatever the retries.

MQTT QoS 1 confirms delivery with a PUBACK. When the PUBACK arrives after the
timeout (a slow TLS connect eats most of the 5 s budget), the command has
already reached the printer. The old retry loop built a fresh client with a
fresh "published" flag on every attempt, so ``plate gcode "G1 E50"`` could run
three times and then report ``sent: false`` -- inviting the caller to send it
a fourth time. Retries are still fine while nothing has been published (the
connection never came up); once a publish went out, the result is "sent but
unacknowledged", reported distinctly.
"""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from bambu_cli.constants import EXIT_TIMEOUT
from bambu_cli.errors import BambuError, CommandUnconfirmed
from bambu_cli.protocols import mqtt_cmd
from bambu_cli.protocols.mqtt_session import MqttSession
from tests.test_mqtt_session import FakeBrokerClient, _printer

PAYLOAD = '{"print":{"command":"gcode_line","param":"G1 E50"}}'


class _SlowAck:
    """The broker takes the publish, but the PUBACK lands after the timeout."""

    published: list = []

    def __init__(self, printer, *args):
        self.on_connect = self.on_publish = None

    def user_data_set(self, data):
        pass

    def loop_start(self):
        self.on_connect(self, None, None, 0)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def publish(self, topic, payload, qos=0):
        _SlowAck.published.append(payload)


class _NeverConnects(_SlowAck):
    """TLS/CONNACK never completes within the timeout: nothing is published."""

    attempts = 0

    def loop_start(self):
        _NeverConnects.attempts += 1


def _one_shot_printer():
    return SimpleNamespace(simulation_mode=False, serial="SN", mqtt_timeout=0.05, ip="192.0.2.1", _mqtt_session=None)


@pytest.fixture(autouse=True)
def _reset_fakes():
    _SlowAck.published = []
    _NeverConnects.attempts = 0


def test_one_shot_publishes_once_then_reports_unconfirmed():
    with mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None), pytest.raises(CommandUnconfirmed) as caught:
        mqtt_cmd.send_command(_one_shot_printer(), PAYLOAD, timeout=0.05, client_factory=_SlowAck, sleep=lambda s: None)
    assert len(_SlowAck.published) == 1
    assert caught.value.exit_code == EXIT_TIMEOUT
    assert caught.value.extra["sent"] is True and caught.value.extra["acknowledged"] is False


def test_one_shot_still_retries_while_nothing_was_published():
    with mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None):
        result = mqtt_cmd.send_command(
            _one_shot_printer(), PAYLOAD, timeout=0.01, retries=2, client_factory=_NeverConnects, sleep=lambda s: None
        )
    assert result is False
    assert _NeverConnects.attempts == 3
    assert _SlowAck.published == []


class _SilentAckClient(FakeBrokerClient):
    """A held-session broker that never sends PUBACK for the command."""

    def publish(self, topic, payload, qos=0):
        self.publishes.append((topic, payload, qos))
        return mock.MagicMock(rc=0)


def test_held_session_publishes_once_then_reports_unconfirmed():
    clients = []

    def factory(_printer):
        client = _SilentAckClient()
        clients.append(client)
        return client

    printer = _printer()
    printer._mqtt_session = MqttSession(printer, client_factory=factory, sleep=lambda s: None)
    with pytest.raises(CommandUnconfirmed):
        mqtt_cmd.send_command(printer, PAYLOAD, timeout=0.01, retries=2)
    commands = [p for c in clients for (_t, p, qos) in c.publishes if qos == 1]
    assert commands == [PAYLOAD]
    # A later reconnect must not flush the abandoned command either.
    clients[0].force_drop()
    printer.status(timeout=0.2, require_complete=False)
    commands = [p for c in clients for (_t, p, qos) in c.publishes if qos == 1]
    assert commands == [PAYLOAD]
    printer.release_mqtt()


def test_gcode_command_reports_sent_but_unacknowledged(capsys):
    from bambu_cli.commands.gcode import cmd_gcode

    class _Printer:
        def send_command(self, payload):
            raise CommandUnconfirmed("sent, not acknowledged", extra={"sent": True, "acknowledged": False})

    ctx = SimpleNamespace(printer=lambda: _Printer())
    args = argparse.Namespace(code="G1 E50", confirm=True, json=True)
    with pytest.raises(BambuError) as caught:
        cmd_gcode(args, ctx=ctx)
    assert caught.value.exit_code == EXIT_TIMEOUT
    assert caught.value.extra == {"gcode": "G1 E50", "sent": True, "acknowledged": False}
    assert caught.value.next_command == ["status", "--json"]
    assert json.loads(json.dumps(caught.value.to_error_payload("gcode")))["sent"] is True


class _AckDuringTeardown(_SlowAck):
    """The PUBACK arrives while the network loop is being stopped."""

    def loop_stop(self):
        self.on_publish(self, None, 1)


def test_ack_that_lands_during_teardown_counts():
    # Found in review: the decision used the already-expired wait() result, so
    # an acknowledged command was reported as unacknowledged (exit 6).
    with mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None):
        result = mqtt_cmd.send_command(
            _one_shot_printer(), PAYLOAD, timeout=0.02, client_factory=_AckDuringTeardown, sleep=lambda s: None
        )
    assert result is True
    assert len(_SlowAck.published) == 1


def test_send_command_publish_nonzero_rc_does_not_mark_published_and_retries():
    calls = []

    class _RcFailThenOk(_SlowAck):
        def __init__(self, printer, *args):
            super().__init__(printer, *args)
            self.attempt = len(calls)
            calls.append(self.attempt)

        def publish(self, topic, payload, qos=0):
            _SlowAck.published.append((self.attempt, payload))
            if self.attempt == 0:
                return SimpleNamespace(rc=4)
            self.on_publish(self, None, 1)
            return SimpleNamespace(rc=0)

    sleeps = []
    with mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None):
        result = mqtt_cmd.send_command(
            _one_shot_printer(), PAYLOAD, timeout=0.05, retries=1, client_factory=_RcFailThenOk, sleep=sleeps.append
        )
    assert result is True
    assert len(calls) == 2
    assert sleeps == [1]

    calls.clear()
    with mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None):
        failed = mqtt_cmd.send_command(
            _one_shot_printer(),
            PAYLOAD,
            timeout=0.05,
            retries=0,
            client_factory=lambda p: type(
                "_AlwaysRcFail",
                (_SlowAck,),
                {"publish": lambda self, topic, payload, qos=0: SimpleNamespace(rc=4)},
            )(p),
            sleep=lambda s: None,
        )
    assert failed is False


def test_send_command_publish_exception_does_not_mark_published():
    class _PublishRaises(_SlowAck):
        def publish(self, topic, payload, qos=0):
            raise OSError("broken pipe")

    sleeps = []
    with mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None):
        result = mqtt_cmd.send_command(
            _one_shot_printer(), PAYLOAD, timeout=0.05, retries=1, client_factory=_PublishRaises, sleep=sleeps.append
        )
    assert result is False
    assert sleeps == [1]


def test_send_command_tls_error_raises_immediately_without_retry():
    import ssl

    from bambu_cli.errors import TLSError

    sleeps = []
    with (
        mock.patch.object(mqtt_cmd, "_connect", side_effect=ssl.SSLCertVerificationError("bad cert")),
        mock.patch.object(
            mqtt_cmd,
            "classify_tls_error",
            return_value=TLSError("pin mismatch", transport="mqtt", reason="pin_mismatch"),
        ),
        pytest.raises(TLSError),
    ):
        mqtt_cmd.send_command(
            _one_shot_printer(), PAYLOAD, timeout=0.05, retries=2, client_factory=_SlowAck, sleep=sleeps.append
        )
    assert sleeps == []


def _msg(payload):
    return SimpleNamespace(payload=json.dumps(payload).encode() if isinstance(payload, dict) else payload)


class _StatusClient:
    def __init__(self, *, on_connect_frames=(), on_teardown_frames=(), rc=0, on_connect_exc=None):
        self.on_connect_frames = list(on_connect_frames)
        self.on_teardown_frames = list(on_teardown_frames)
        self.rc = rc
        self.on_connect_exc = on_connect_exc
        self.on_connect = self.on_message = None

    def user_data_set(self, data):
        pass

    def subscribe(self, topic):
        if self.on_connect_exc is not None:
            raise self.on_connect_exc

    def publish(self, topic, payload, qos=0):
        return SimpleNamespace(rc=0)

    def loop_start(self):
        self.on_connect(self, None, None, self.rc)
        for frame in self.on_connect_frames:
            self.on_message(self, None, _msg(frame))

    def loop_stop(self):
        for frame in self.on_teardown_frames:
            self.on_message(self, None, _msg(frame))

    def disconnect(self):
        pass


def test_get_status_require_complete_false_ignores_empty_print_dict():
    empty_only = _StatusClient(on_connect_frames=[{"print": {}}])
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: empty_only),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: lambda _d: None),
    ):
        assert mqtt_cmd.get_status(_one_shot_printer(), timeout=0.01, retries=0, require_complete=False) is None

    empty_then_real = _StatusClient(
        on_connect_frames=[b"{bad", {"info": {}}, {"print": {}}, {"print": {"gcode_state": "IDLE"}}]
    )
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: empty_then_real),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: lambda _d: None),
    ):
        res = mqtt_cmd.get_status(_one_shot_printer(), timeout=0.05, retries=0, require_complete=False)
    assert res == {"gcode_state": "IDLE"}

    rc_fail_status = _StatusClient(rc=5)
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: rc_fail_status),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: lambda _d: None),
    ):
        assert mqtt_cmd.get_status(_one_shot_printer(), timeout=0.05, retries=1) is None


def test_get_status_teardown_partial_does_not_complete_and_complete_returns():
    from bambu_cli.errors import PrinterStatusIncomplete

    partial_client = _StatusClient(
        on_connect_frames=[{"print": {"gcode_state": "RUNNING"}}],
        on_teardown_frames=[{"print": {"mc_percent": 50}}],
    )
    sleeps = []
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: partial_client),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
        pytest.raises(PrinterStatusIncomplete) as caught,
    ):
        mqtt_cmd.get_status(_one_shot_printer(), timeout=0.01, retries=1, require_complete=True)
    assert sleeps == [1]
    assert set(caught.value.detail["missing_keys"]) == {"bed_temper", "nozzle_temper"}

    complete_on_teardown = _StatusClient(
        on_connect_frames=[{"print": {"gcode_state": "IDLE", "mc_percent": 0}}],
        on_teardown_frames=[{"print": {"bed_temper": 25, "nozzle_temper": 25}}],
    )
    sleeps.clear()
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: complete_on_teardown),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
    ):
        res = mqtt_cmd.get_status(_one_shot_printer(), timeout=0.01, retries=2, require_complete=True)
    assert res == {"gcode_state": "IDLE", "mc_percent": 0, "bed_temper": 25, "nozzle_temper": 25}
    assert sleeps == []


def test_get_status_tls_and_oserror_and_setup_exception():
    import ssl

    from bambu_cli.errors import TLSError

    sleeps = []
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: _StatusClient()),
        mock.patch.object(mqtt_cmd, "_connect", side_effect=ssl.SSLCertVerificationError("bad cert")),
        mock.patch.object(
            mqtt_cmd,
            "classify_tls_error",
            return_value=TLSError("pin mismatch", transport="mqtt", reason="pin_mismatch"),
        ),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
        pytest.raises(TLSError),
    ):
        mqtt_cmd.get_status(_one_shot_printer(), timeout=0.01, retries=2)
    assert sleeps == []

    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: _StatusClient()),
        mock.patch.object(mqtt_cmd, "_connect", side_effect=OSError("net down")),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
    ):
        assert mqtt_cmd.get_status(_one_shot_printer(), timeout=0.01, retries=1) is None
    assert sleeps == [1]

    setup_err_client = _StatusClient(on_connect_exc=RuntimeError("subscribe failed"))
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: setup_err_client),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: lambda _d: None),
    ):
        assert mqtt_cmd.get_status(_one_shot_printer(), timeout=0.01, retries=0) is None


def test_get_version_paths_and_teardown_recheck():
    import ssl

    from bambu_cli.errors import TLSError

    # Malformed frame ignored (line 391), then late version reply during teardown
    late_client = _StatusClient(
        on_connect_frames=[b"{not json"],
        on_teardown_frames=[{"info": {"command": "get_version", "module": [{"name": "ota", "sw_ver": "01.08"}]}}],
    )
    sleeps = []
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: late_client),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
    ):
        mods = mqtt_cmd.get_version(_one_shot_printer(), timeout=0.01, retries=1)
    assert mods == [{"name": "ota", "sw_ver": "01.08"}]
    assert sleeps == []

    # Connect rc != 0 returns None immediately without retry
    rc_fail_client = _StatusClient(rc=5)
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: rc_fail_client),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
    ):
        assert mqtt_cmd.get_version(_one_shot_printer(), timeout=0.01, retries=1) is None
    assert sleeps == []

    # Timeout retries with sleep, and on_connect setup exception is caught safely
    setup_err_client = _StatusClient(on_connect_exc=RuntimeError("subscribe failed"))
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: setup_err_client),
        mock.patch.object(mqtt_cmd, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
    ):
        assert mqtt_cmd.get_version(_one_shot_printer(), timeout=0.01, retries=1) is None
    assert sleeps == [1]

    # Non-TLS OSError retries then returns None
    sleeps.clear()
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: _StatusClient()),
        mock.patch.object(mqtt_cmd, "_connect", side_effect=OSError("net down")),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
    ):
        assert mqtt_cmd.get_version(_one_shot_printer(), timeout=0.01, retries=1) is None
    assert sleeps == [1]

    # TLS error raises immediately without retry
    sleeps.clear()
    with (
        mock.patch.object(mqtt_cmd, "_client_factory", lambda _f: lambda _p: _StatusClient()),
        mock.patch.object(mqtt_cmd, "_connect", side_effect=ssl.SSLCertVerificationError("bad cert")),
        mock.patch.object(
            mqtt_cmd,
            "classify_tls_error",
            return_value=TLSError("pin mismatch", transport="mqtt", reason="pin_mismatch"),
        ),
        mock.patch.object(mqtt_cmd, "_sleep", lambda _s: sleeps.append),
        pytest.raises(TLSError),
    ):
        mqtt_cmd.get_version(_one_shot_printer(), timeout=0.01, retries=2)
    assert sleeps == []
