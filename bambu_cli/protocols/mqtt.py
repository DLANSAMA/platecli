"""MQTT transport facade.

Implementations live in ``mqtt_tls``, ``mqtt_cmd``, ``mqtt_print``,
``mqtt_monitor``, and ``mqtt_session``. This module re-exports the public
names so existing imports and test patches on ``bambu_cli.protocols.mqtt``
keep working.
"""

from __future__ import annotations

import importlib
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bambu_cli.protocols.mqtt_cmd import (
        _REQUIRED_STATUS_KEYS,
        TERMINAL_GCODE_STATES,
        get_status,
        get_version,
        send_command,
        status_is_complete,
    )
    from bambu_cli.protocols.mqtt_monitor import _status_event, monitor_status
    from bambu_cli.protocols.mqtt_print import _printer_error_hex, ensure_ready_to_print, execute_print_command
    from bambu_cli.protocols.mqtt_session import MqttSession
    from bambu_cli.protocols.mqtt_tls import (
        PinningSSLContext,
        _mqtt_connect,
        _require_mqtt,
        _SimMqttClient,
        create_mqtt_client,
        mqtt,
        pinning_ssl_context,
        probe_cert_fingerprint,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "_REQUIRED_STATUS_KEYS": ("bambu_cli.protocols.mqtt_cmd", "_REQUIRED_STATUS_KEYS"),
    "TERMINAL_GCODE_STATES": ("bambu_cli.protocols.mqtt_cmd", "TERMINAL_GCODE_STATES"),
    "get_status": ("bambu_cli.protocols.mqtt_cmd", "get_status"),
    "get_version": ("bambu_cli.protocols.mqtt_cmd", "get_version"),
    "send_command": ("bambu_cli.protocols.mqtt_cmd", "send_command"),
    "status_is_complete": ("bambu_cli.protocols.mqtt_cmd", "status_is_complete"),
    "_status_event": ("bambu_cli.protocols.mqtt_monitor", "_status_event"),
    "monitor_status": ("bambu_cli.protocols.mqtt_monitor", "monitor_status"),
    "_printer_error_hex": ("bambu_cli.protocols.mqtt_print", "_printer_error_hex"),
    "ensure_ready_to_print": ("bambu_cli.protocols.mqtt_print", "ensure_ready_to_print"),
    "execute_print_command": ("bambu_cli.protocols.mqtt_print", "execute_print_command"),
    "MqttSession": ("bambu_cli.protocols.mqtt_session", "MqttSession"),
    "PinningSSLContext": ("bambu_cli.protocols.mqtt_tls", "PinningSSLContext"),
    "_mqtt_connect": ("bambu_cli.protocols.mqtt_tls", "_mqtt_connect"),
    "_require_mqtt": ("bambu_cli.protocols.mqtt_tls", "_require_mqtt"),
    "_SimMqttClient": ("bambu_cli.protocols.mqtt_tls", "_SimMqttClient"),
    "create_mqtt_client": ("bambu_cli.protocols.mqtt_tls", "create_mqtt_client"),
    "mqtt": ("bambu_cli.protocols.mqtt_tls", "mqtt"),
    "pinning_ssl_context": ("bambu_cli.protocols.mqtt_tls", "pinning_ssl_context"),
    "probe_cert_fingerprint": ("bambu_cli.protocols.mqtt_tls", "probe_cert_fingerprint"),
}

__all__ = [
    "TERMINAL_GCODE_STATES",
    "PinningSSLContext",
    "_REQUIRED_STATUS_KEYS",
    "_SimMqttClient",
    "_mqtt_connect",
    "_printer_error_hex",
    "_require_mqtt",
    "_status_event",
    "MqttSession",
    "create_mqtt_client",
    "ensure_ready_to_print",
    "execute_print_command",
    "get_status",
    "get_version",
    "monitor_status",
    "mqtt",
    "pinning_ssl_context",
    "probe_cert_fingerprint",
    "send_command",
    "status_is_complete",
    "time",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
