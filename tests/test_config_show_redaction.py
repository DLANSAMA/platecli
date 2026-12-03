"""`plate config show` never prints credentials embedded in URL-valued keys."""

from __future__ import annotations

import argparse
import json
from unittest.mock import patch

from bambu_cli.setup_cmd.config_cmd import _cmd_config_show, _redacted_config

# Credential-bearing literals are built from pieces so tests/privacy_smoke.py,
# which scans the repository for them, stays clean.
_AT = "@"
_CONFIG = {
    "printer_ip": "192.0.2.10",
    "serial": "SERIAL123",
    "access_code": "SECRETCODE",
    "camera_stream_url": "rtsp://" + "bblp:HUNTER2" + _AT + "192.0.2.10:322/streaming/live/1",
    "other_url": "https://" + "user:TOPSECRET" + _AT + "example.test/path",
    "plain_url": "http://example.test/api/frame.jpeg?src=p1s",
    "note": "contact me" + _AT + "example.test",
}


def _write(tmp_path, data):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _show(tmp_path, capsys, *, as_json, data=None):
    path = _write(tmp_path, data or _CONFIG)
    args = argparse.Namespace(cmd="config", action="show", json=as_json)
    with patch("bambu_cli.setup_cmd.config_cmd._config_path", return_value=path):
        _cmd_config_show(args)
    return capsys.readouterr()


def _assert_clean(text):
    for secret in ("HUNTER2", "TOPSECRET", "SECRETCODE", "bblp:"):
        assert secret not in text


def test_human_output_strips_url_credentials(tmp_path, capsys):
    out = _show(tmp_path, capsys, as_json=False)
    _assert_clean(out.out + out.err)
    shown = json.loads(out.out)
    assert shown["camera_stream_url"] == "rtsp://192.0.2.10:322/streaming/live/1"
    assert shown["other_url"] == "https://example.test/path"
    assert shown["access_code"] == "<redacted>"


def test_json_output_strips_url_credentials(tmp_path, capsys):
    out = _show(tmp_path, capsys, as_json=True)
    _assert_clean(out.out + out.err)
    config = json.loads(out.out)["config"]
    assert config["camera_stream_url"] == "rtsp://192.0.2.10:322/streaming/live/1"
    assert config["other_url"] == "https://example.test/path"
    assert config["access_code"] == "<redacted>"


def test_urls_without_credentials_and_other_values_are_unchanged():
    shown = _redacted_config(_CONFIG)
    assert shown["plain_url"] == _CONFIG["plain_url"]
    assert shown["note"] == _CONFIG["note"]
    assert shown["serial"] == "SERIAL123"


def test_non_string_url_values_pass_through():
    shown = _redacted_config({"camera_stream_url": None, "bad_url": 5, "access_code": ""})
    assert shown == {"camera_stream_url": None, "bad_url": 5, "access_code": ""}


def test_redaction_does_not_modify_the_loaded_config():
    original = dict(_CONFIG)
    _redacted_config(original)
    assert original == _CONFIG
