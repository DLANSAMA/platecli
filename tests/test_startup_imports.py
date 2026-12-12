"""Import-hygiene regression tests for CLI cold-start laziness."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _run_cli_and_collect_modules(argv: list[str], tmpdir: str) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
    """Run ``bambu_cli.bambu.main()`` in a fresh subprocess and return (result, loaded_modules)."""
    code = (
        "import contextlib, io, json, sys\n"
        "import bambu_cli.bambu as _entry\n"
        f"sys.argv = ['plate', *{argv!r}]\n"
        "out = io.StringIO()\n"
        "with contextlib.redirect_stdout(out):\n"
        "    _entry.main()\n"
        "payload = {'stdout': out.getvalue(), 'modules': sorted(sys.modules)}\n"
        "sys.stdout.write(json.dumps(payload))\n"
    )
    env = {**os.environ, "XDG_CONFIG_HOME": tmpdir, "NO_COLOR": "1"}
    env.pop("BAMBU_CLI", None)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        cwd=str(ROOT),
        env=env,
    )
    assert proc.returncode == 0, f"subprocess failed ({proc.returncode}): {proc.stderr}"
    data = json.loads(proc.stdout)
    return proc, data["modules"], data["stdout"]


def _assert_not_loaded(loaded: list[str], forbidden: list[str]) -> None:
    loaded_set = set(loaded)
    present = [
        name
        for name in forbidden
        if name in loaded_set or any(mod.startswith(name + ".") for mod in loaded_set)
    ]
    assert not present, f"Unexpected modules loaded during CLI startup: {present}"


def test_version_skips_heavy_startup_imports():
    with tempfile.TemporaryDirectory() as td:
        _, modules, cli_stdout = _run_cli_and_collect_modules(["--version"], td)

    assert cli_stdout.startswith("plate ")
    _assert_not_loaded(
        modules,
        [
            "bambu_cli.printer",
            "bambu_cli.contracts",
            "bambu_cli.protocols.mqtt",
            "paho",
            "ftplib",
            "rich",
            "bambu_cli.setup_cmd",
            "bambu_cli.commands",
        ],
    )


def test_sim_status_human_skips_contract_models():
    with tempfile.TemporaryDirectory() as td:
        _, modules, _ = _run_cli_and_collect_modules(["--sim", "status"], td)

    _assert_not_loaded(
        modules,
        [
            "bambu_cli.contracts",
            "paho",
            "ftplib",
            "bambu_cli.setup_cmd",
            "bambu_cli.slicer",
            "bambu_cli.mesh",
            "bambu_cli.job",
        ],
    )


def test_sim_status_json_skips_unused_imports():
    with tempfile.TemporaryDirectory() as td:
        _, modules, cli_stdout = _run_cli_and_collect_modules(["--sim", "status", "--json"], td)

    payload = json.loads(cli_stdout)
    assert payload["status"] == "ok"
    assert payload["command"] == "status"
    assert "bambu_cli.contracts.status" in modules
    _assert_not_loaded(
        modules,
        [
            "importlib.metadata",
            "rich",
            "paho",
            "ftplib",
            "bambu_cli.setup_cmd",
            "bambu_cli.slicer",
            "bambu_cli.mesh",
            "bambu_cli.job",
            "bambu_cli.commands.files",
            "bambu_cli.contracts.ams",
            "bambu_cli.contracts.device",
            "bambu_cli.contracts.envelopes",
            "bambu_cli.contracts.files",
            "bambu_cli.contracts.job",
            "bambu_cli.contracts.setup",
            "bambu_cli.contracts.slicer",
        ],
    )


def test_lazy_facades_dir_and_unknown_attr():
    import bambu_cli.commands as commands_mod
    import bambu_cli.protocols.mqtt as mqtt_mod
    import bambu_cli.protocols.mqtt_tls as mqtt_tls_mod

    assert "cmd_status" in dir(commands_mod)
    assert "get_status" in dir(mqtt_mod)

    with pytest.raises(AttributeError):
        getattr(commands_mod, "definitely_not_a_command")
    with pytest.raises(AttributeError):
        getattr(mqtt_mod, "definitely_not_an_mqtt_export")
    with pytest.raises(AttributeError):
        getattr(mqtt_tls_mod, "definitely_not_an_mqtt_tls_attr")


def test_setup_logging_json_mode_skips_rich():
    import bambu_cli.cli as cli_mod

    mock_root = MagicMock()
    mock_root.handlers = []
    with (
        patch("bambu_cli.cli.logging") as mock_logging,
        patch("bambu_cli.cli.sys") as mock_sys,
        patch("bambu_cli.cli.logger") as mock_logger,
        patch.dict("sys.modules", {"rich": None, "rich.console": None, "rich.logging": None, "rich.traceback": None}),
    ):
        mock_logging.getLogger.return_value = mock_root
        cli_mod.setup_logging(verbose=False, json_mode=True)

        mock_logging.StreamHandler.assert_called_once_with(mock_sys.stderr)
        mock_logging.Formatter.assert_called_once_with("%(levelname)s: %(message)s")
        mock_logger.setLevel.assert_called_once_with(mock_logging.INFO)
        assert mock_logger.propagate is False
