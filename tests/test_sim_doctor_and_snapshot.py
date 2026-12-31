"""Unit and CLI subprocess tests for --sim guards in doctor and snapshot."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.errors import BambuError
from tests.bambu_test_base import settings_ctx

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "scripts" / "bambu.py"


def _run_cli(args: list[str], *, home: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(CLI_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _write_config(home: Path) -> Path:
    cfg_dir = home / ".config" / "bambu_cli"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "printer_ip": "127.0.0.1",
                "serial": "SIMTESTSERIAL",
                "access_code": "SIMTESTCODE",
                "model": "P1S",
                "nozzle": "0.4",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return cfg_path


# ---------------------------------------------------------------------------
# Unit tests: doctor --sim
# ---------------------------------------------------------------------------


def test_doctor_sim_skips_config_tls_probe_and_pinning(tmp_path):
    from bambu_cli.commands.doctor import cmd_doctor
    from bambu_cli.context import get_current

    out_path = tmp_path / "caps.json"
    args = SimpleNamespace(json=True, output=str(out_path), verbose=False, network_timeout=None, printer=None)

    with (
        settings_ctx(simulation=True, printer_model="P1S"),
        patch("bambu_cli.commands.doctor.load_config", side_effect=AssertionError("load_config must not run")) as m_load,
        patch(
            "bambu_cli.protocols.mqtt.probe_cert_fingerprint",
            side_effect=AssertionError("probe_cert_fingerprint must not run"),
        ) as m_probe,
        patch(
            "bambu_cli.commands.doctor._offer_pin_fingerprint",
            side_effect=AssertionError("_offer_pin_fingerprint must not run"),
        ) as m_pin,
        patch("bambu_cli.utils.emit_json") as m_emit,
    ):
        cmd_doctor(args, ctx=get_current())

    m_load.assert_not_called()
    m_probe.assert_not_called()
    m_pin.assert_not_called()

    payload = m_emit.call_args[0][0]
    assert payload["command"] == "doctor"
    assert payload["status"] == "ok"
    assert payload["ok"] is True
    assert payload["printer_reachable"] is True
    assert payload["certificate_fingerprint"] is None
    caps = payload["capabilities"]["capabilities"]
    assert caps["camera_snapshot"] is False
    assert "simulation" in caps["camera_snapshot_note"].lower()
    assert "no camera" in caps["camera_snapshot_note"].lower()


def test_doctor_sim_skips_pinning_even_if_ftp_has_fingerprint(tmp_path):
    """Defense in depth: even if an FTP stub exposes peer_fingerprint, --sim never offers to pin."""
    from bambu_cli.commands.doctor import cmd_doctor
    from bambu_cli.context import get_current

    out_path = tmp_path / "caps.json"
    args = SimpleNamespace(json=False, output=str(out_path), verbose=False, network_timeout=None, printer=None)

    fake_ftp = MagicMock()
    fake_ftp.peer_fingerprint = "a" * 64
    fake_ftp.__enter__.return_value = fake_ftp
    fake_ftp.__exit__.return_value = False

    with (
        settings_ctx(simulation=True, printer_model="P1S"),
        patch("bambu_cli.printer.BambuPrinter.get_ftp_client", return_value=fake_ftp),
        patch("bambu_cli.commands.doctor._offer_pin_fingerprint") as m_pin,
        patch("bambu_cli.logging_utils._BACKEND") as m_logger,
    ):
        cmd_doctor(args, ctx=get_current())

    m_pin.assert_not_called()
    logged = "\n".join(str(call[0][0]) for call in m_logger.info.call_args_list)
    assert "cert_fingerprint" not in logged


# ---------------------------------------------------------------------------
# Unit tests: snapshot --sim
# ---------------------------------------------------------------------------


def test_snapshot_sim_without_streamer_flag_reports_no_camera_immediately(tmp_path):
    from bambu_cli.commands.snapshot import cmd_snapshot
    from bambu_cli.context import get_current

    loader, run, urlopen = MagicMock(), MagicMock(), MagicMock()
    args = SimpleNamespace(output=str(tmp_path / "s.jpg"), json=False, allow_camera_streamer=False, unique=False)
    with settings_ctx(simulation=True, camera_allow_streamer=False):
        with pytest.raises(BambuError) as cm:
            cmd_snapshot(
                args,
                ctx=get_current(),
                grab_frame=lambda _p: None,
                which=lambda _n: "/usr/bin/docker",
                subprocess_run=run,
                access_code_loader=loader,
                urlopen=urlopen,
            )

    assert cm.value.exit_code == 2
    msg = str(cm.value)
    assert "simulation mode has no camera" in msg.lower()
    assert "--allow-camera-streamer" not in msg
    assert "camera_allow_streamer" not in msg
    loader.assert_not_called()
    run.assert_not_called()
    urlopen.assert_not_called()


def test_snapshot_sim_with_and_without_streamer_flag_emit_identical_error(tmp_path):
    from bambu_cli.commands.snapshot import cmd_snapshot
    from bambu_cli.context import get_current

    messages = []
    for allow in (False, True):
        loader, run = MagicMock(), MagicMock()
        args = SimpleNamespace(output=str(tmp_path / f"s_{allow}.jpg"), json=False, allow_camera_streamer=allow, unique=False)
        with settings_ctx(simulation=True, camera_allow_streamer=allow):
            with pytest.raises(BambuError) as cm:
                cmd_snapshot(
                    args,
                    ctx=get_current(),
                    grab_frame=lambda _p: None,
                    which=lambda _n: "/usr/bin/docker",
                    subprocess_run=run,
                    access_code_loader=loader,
                )
        assert cm.value.exit_code == 2
        loader.assert_not_called()
        run.assert_not_called()
        messages.append(str(cm.value))

    assert messages[0] == messages[1]
    assert "--allow-camera-streamer" not in messages[0]


def test_snapshot_sim_custom_grab_frame_injection_still_succeeds(tmp_path):
    from bambu_cli.commands.snapshot import cmd_snapshot
    from bambu_cli.context import get_current

    out = tmp_path / "injected.jpg"
    jpeg = b"\xff\xd8\xff\xe0test-jpeg\xff\xd9"
    args = SimpleNamespace(output=str(out), json=False, allow_camera_streamer=False, unique=False)
    with settings_ctx(simulation=True):
        cmd_snapshot(args, ctx=get_current(), grab_frame=lambda _p: jpeg)

    assert out.read_bytes() == jpeg


def test_snapshot_sim_default_grab_frame_none_skips_direct_grab(tmp_path):
    from bambu_cli.commands.snapshot import cmd_snapshot
    from bambu_cli.context import get_current

    args = SimpleNamespace(output=str(tmp_path / "sim.jpg"), json=False, allow_camera_streamer=False, unique=False)
    with (
        settings_ctx(simulation=True, printer_model="P1S"),
        patch(
            "bambu_cli.commands.snapshot._grab_camera_frame_direct",
            side_effect=AssertionError("must not attempt direct grab in --sim"),
        ),
        pytest.raises(BambuError) as cm,
    ):
        cmd_snapshot(args, ctx=get_current())

    assert cm.value.exit_code == 2
    assert "simulation mode has no camera" in str(cm.value).lower()


# ---------------------------------------------------------------------------
# CLI subprocess tests
# ---------------------------------------------------------------------------


def test_cli_sim_doctor_without_config_succeeds(tmp_path):
    home = tmp_path / "empty_home"
    home.mkdir()
    out_path = tmp_path / "caps.json"

    proc = _run_cli(["--sim", "doctor", "--output", str(out_path), "--json"], home=home)
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"

    payload = json.loads(proc.stdout)
    assert payload["command"] == "doctor"
    assert payload["status"] == "ok"
    assert payload["ok"] is True
    assert payload["printer_reachable"] is True
    assert payload["certificate_fingerprint"] is None
    caps = payload["capabilities"]["capabilities"]
    assert caps["camera_snapshot"] is False
    assert "simulation" in caps["camera_snapshot_note"].lower()
    assert out_path.exists()


def test_cli_sim_doctor_with_existing_config_leaves_config_untouched(tmp_path):
    home = tmp_path / "configured_home"
    home.mkdir()
    cfg_path = _write_config(home)
    before = cfg_path.read_text(encoding="utf-8")
    out_path = tmp_path / "caps.json"

    proc = _run_cli(["--sim", "doctor", "--output", str(out_path), "--json"], home=home)
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"

    payload = json.loads(proc.stdout)
    assert payload["printer_reachable"] is True
    assert payload["certificate_fingerprint"] is None
    assert cfg_path.read_text(encoding="utf-8") == before


def test_cli_sim_snapshot_without_and_with_streamer_flag(tmp_path):
    home = tmp_path / "snap_home"
    home.mkdir()
    out1 = tmp_path / "snap1.jpg"
    out2 = tmp_path / "snap2.jpg"

    proc1 = _run_cli(["--sim", "snapshot", "--output", str(out1), "--json"], home=home)
    assert proc1.returncode == 2, f"stderr={proc1.stderr!r} stdout={proc1.stdout!r}"
    payload1 = json.loads(proc1.stdout)
    assert payload1["command"] == "snapshot"
    assert payload1["status"] == "error"
    assert payload1["failed_step"] == "grab"
    assert payload1["exit_code"] == 2
    assert "simulation mode has no camera" in payload1["error"].lower()
    assert "--allow-camera-streamer" not in payload1["error"]

    proc2 = _run_cli(
        ["--sim", "snapshot", "--allow-camera-streamer", "--output", str(out2), "--json"],
        home=home,
    )
    assert proc2.returncode == 2, f"stderr={proc2.stderr!r} stdout={proc2.stdout!r}"
    payload2 = json.loads(proc2.stdout)
    assert payload2["command"] == "snapshot"
    assert payload2["status"] == "error"
    assert payload2["failed_step"] == "grab"
    assert payload2["exit_code"] == 2
    assert payload2["error"] == payload1["error"]
    assert not out1.exists()
    assert not out2.exists()
