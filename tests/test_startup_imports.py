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


def _isolated_cli_env(tmpdir: str) -> dict[str, str]:
    """Return a cross-platform isolated environment rooted at ``tmpdir``."""
    root = pathlib.Path(tmpdir)
    home = root / "home"
    xdg = root / "xdg"
    appdata = root / "appdata"
    localappdata = root / "localappdata"
    for path in (home, xdg, appdata, localappdata):
        path.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "APPDATA": str(appdata),
        "LOCALAPPDATA": str(localappdata),
        "NO_COLOR": "1",
    }
    env.pop("BAMBU_CLI", None)
    return env


def _platform_config_path(tmpdir: str) -> pathlib.Path:
    """Return the platform-native config path under ``_isolated_cli_env(tmpdir)``."""
    root = pathlib.Path(tmpdir)
    if sys.platform == "win32":
        return root / "appdata" / "bambu" / "config.json"
    if sys.platform == "darwin":
        return root / "home" / "Library" / "Application Support" / "bambu" / "config.json"
    return root / "xdg" / "bambu" / "config.json"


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
    env = _isolated_cli_env(tmpdir)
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


def _import_module_and_collect(module_name: str) -> list[str]:
    """Import ``module_name`` in a fresh subprocess and return ``sorted(sys.modules)``."""
    code = f"import importlib, json, sys\nimportlib.import_module({module_name!r})\nsys.stdout.write(json.dumps(sorted(sys.modules)))\n"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"subprocess failed ({proc.returncode}): {proc.stderr}"
    return json.loads(proc.stdout)


def _assert_not_loaded(loaded: list[str], forbidden: list[str]) -> None:
    loaded_set = set(loaded)
    present = [
        name
        for name in forbidden
        if name in loaded_set or any(mod.startswith(name + ".") for mod in loaded_set)
    ]
    assert not present, f"Unexpected modules loaded during CLI startup: {present}"


def test_import_download_naming_skips_heavy_submodules():
    modules = _import_module_and_collect("bambu_cli.download.naming")

    _assert_not_loaded(
        modules,
        [
            "bambu_cli.download.downloader",
            "bambu_cli.download.html_links",
            "bambu_cli.netsafety",
            "bambu_cli.printables",
            "http.client",
            "html.parser",
            "ssl",
        ],
    )


def test_import_slicer_options_skips_heavy_submodules():
    modules = _import_module_and_collect("bambu_cli.slicer.options")

    _assert_not_loaded(
        modules,
        [
            "bambu_cli.slicer.cmd",
            "bambu_cli.slicer.orca",
            "bambu_cli.slicer.profiles",
            "bambu_cli.slicer.step_convert",
            "bambu_cli.mesh",
        ],
    )


def test_import_commands_files_skips_heavy_submodules():
    modules = _import_module_and_collect("bambu_cli.commands.files")

    _assert_not_loaded(
        modules,
        [
            "bambu_cli.slicer",
            "bambu_cli.mesh",
            "bambu_cli.download.downloader",
            "bambu_cli.download.html_links",
            "bambu_cli.netsafety",
            "bambu_cli.printables",
            "http.client",
            "html.parser",
            "ssl",
        ],
    )


def test_sim_files_json_skips_unused_imports():
    with tempfile.TemporaryDirectory() as td:
        _, modules, cli_stdout = _run_cli_and_collect_modules(["--sim", "files", "--json"], td)

    payload = json.loads(cli_stdout)
    assert payload["status"] == "ok"
    assert payload["command"] == "files"
    _assert_not_loaded(
        modules,
        [
            "bambu_cli.slicer",
            "bambu_cli.mesh",
            "bambu_cli.download.downloader",
            "bambu_cli.download.html_links",
            "bambu_cli.netsafety",
            "bambu_cli.printables",
            "http.client",
            "html.parser",
        ],
    )


def test_sim_delete_json_skips_unused_imports():
    with tempfile.TemporaryDirectory() as td:
        _, modules, cli_stdout = _run_cli_and_collect_modules(
            ["--sim", "delete", "foo.3mf", "--confirm", "--json"],
            td,
        )

    payload = json.loads(cli_stdout)
    assert payload["status"] == "deleted"
    assert payload["command"] == "delete"
    _assert_not_loaded(
        modules,
        [
            "bambu_cli.slicer",
            "bambu_cli.mesh",
            "bambu_cli.download.downloader",
            "bambu_cli.download.html_links",
            "bambu_cli.netsafety",
            "bambu_cli.printables",
            "http.client",
            "html.parser",
        ],
    )


def test_config_show_json_skips_wizard_and_migrate():
    with tempfile.TemporaryDirectory() as td:
        cfg_path = _platform_config_path(td)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(
                {
                    "printer_ip": "192.0.2.10",
                    "serial": "01P00A000000001",
                    "access_code": "12345678",
                    "model": "P1S",
                }
            ),
            encoding="utf-8",
        )
        if os.name != "nt":
            os.chmod(cfg_path, 0o600)
        _, modules, cli_stdout = _run_cli_and_collect_modules(["config", "show", "--json"], td)

    payload = json.loads(cli_stdout)
    assert payload["status"] == "ok"
    assert payload["command"] == "config"
    _assert_not_loaded(
        modules,
        [
            "bambu_cli.setup_cmd.wizard",
            "bambu_cli.setup_cmd.migrate",
            "bambu_cli.tlspin",
            "ssl",
        ],
    )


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
    import bambu_cli.download as download_mod
    import bambu_cli.protocols.mqtt as mqtt_mod
    import bambu_cli.protocols.mqtt_tls as mqtt_tls_mod
    import bambu_cli.setup_cmd as setup_cmd_mod
    import bambu_cli.slicer as slicer_mod

    assert "cmd_status" in dir(commands_mod)
    assert "get_status" in dir(mqtt_mod)

    for mod, sample_attr in (
        (download_mod, "_safe_remote_name"),
        (slicer_mod, "_is_directory_input"),
        (setup_cmd_mod, "_cmd_config"),
    ):
        assert mod.__all__ == sorted(mod._EXPORTS)
        assert set(mod.__all__).issubset(set(dir(mod)))
        resolved = getattr(mod, sample_attr)
        assert mod.__dict__[sample_attr] is resolved

    with pytest.raises(AttributeError):
        getattr(commands_mod, "definitely_not_a_command")
    with pytest.raises(AttributeError):
        getattr(mqtt_mod, "definitely_not_an_mqtt_export")
    with pytest.raises(AttributeError):
        getattr(mqtt_tls_mod, "definitely_not_an_mqtt_tls_attr")
    with pytest.raises(AttributeError):
        getattr(download_mod, "definitely_not_a_download_export")
    with pytest.raises(AttributeError):
        getattr(slicer_mod, "definitely_not_a_slicer_export")
    with pytest.raises(AttributeError):
        getattr(setup_cmd_mod, "definitely_not_a_setup_export")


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


def test_sim_status_human_skips_rich_traceback_and_pygments():
    with tempfile.TemporaryDirectory() as td:
        _, modules, _ = _run_cli_and_collect_modules(["--sim", "status"], td)

    _assert_not_loaded(
        modules,
        [
            "rich.traceback",
            "pygments",
        ],
    )


def test_setup_logging_installs_lazy_rich_excepthook(monkeypatch):
    import bambu_cli.cli as cli_mod

    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.delitem(sys.modules, "rich.traceback", raising=False)
    try:
        cli_mod.setup_logging(verbose=False)
        assert sys.excepthook is cli_mod._lazy_rich_excepthook
        assert "rich.traceback" not in sys.modules
    finally:
        for h in list(cli_mod.logger.handlers):
            cli_mod.logger.removeHandler(h)


def test_lazy_rich_excepthook_installs_rich_and_writes_to_capsys_stderr(monkeypatch, capsys):
    import rich.traceback as rich_tb

    import bambu_cli.cli as cli_mod

    monkeypatch.setattr(sys, "excepthook", cli_mod._lazy_rich_excepthook)

    real_install = rich_tb.install
    install_calls: list[dict[str, object]] = []

    def _spy_install(*args, **kwargs):
        install_calls.append(kwargs)
        return real_install(*args, **kwargs)

    monkeypatch.setattr(rich_tb, "install", _spy_install)

    def _boom():
        secret_local = "SHOULD_NOT_" + "APPEAR_IN_TRACEBACK"  # noqa: F841
        raise RuntimeError("lazy boom")

    try:
        _boom()
    except RuntimeError:
        exc_type, exc_value, exc_tb = sys.exc_info()
        assert exc_type is not None and exc_value is not None
        cli_mod._lazy_rich_excepthook(exc_type, exc_value, exc_tb)

    assert install_calls == [{"show_locals": False}]
    assert sys.excepthook is not cli_mod._lazy_rich_excepthook
    err = capsys.readouterr().err
    assert "RuntimeError" in err
    assert "lazy boom" in err
    assert "SHOULD_NOT_APPEAR_IN_TRACEBACK" not in err


def test_lazy_rich_excepthook_falls_back_on_import_error(monkeypatch):
    import bambu_cli.cli as cli_mod

    monkeypatch.setattr(sys, "excepthook", cli_mod._lazy_rich_excepthook)
    mock_default = MagicMock()
    monkeypatch.setattr(sys, "__excepthook__", mock_default)

    exc = RuntimeError("import fallback")
    with patch.dict("sys.modules", {"rich.traceback": None}):
        cli_mod._lazy_rich_excepthook(RuntimeError, exc, None)

    mock_default.assert_called_once_with(RuntimeError, exc, None)


def test_lazy_rich_excepthook_falls_back_when_install_leaves_hook_unchanged(monkeypatch):
    import rich.traceback as rich_tb

    import bambu_cli.cli as cli_mod

    monkeypatch.setattr(sys, "excepthook", cli_mod._lazy_rich_excepthook)
    mock_default = MagicMock()
    monkeypatch.setattr(sys, "__excepthook__", mock_default)
    mock_install = MagicMock()
    monkeypatch.setattr(rich_tb, "install", mock_install)

    exc = RuntimeError("noop install fallback")
    cli_mod._lazy_rich_excepthook(RuntimeError, exc, None)

    mock_install.assert_called_once_with(show_locals=False)
    mock_default.assert_called_once_with(RuntimeError, exc, None)