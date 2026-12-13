"""Unit tests for rank-10/20 helpers that were only hit indirectly."""

from __future__ import annotations

from argparse import Namespace
from contextlib import contextmanager
from types import SimpleNamespace

from bambu_cli.argutils import exit_code_from_system_exit, namespace_get, setup_args_provided
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_SUCCESS
from bambu_cli.errors import BambuError
from bambu_cli.job.support import _exit_code_from_error, _last_error_for
from bambu_cli.logging_utils import reset_logger, set_logger
from bambu_cli.paths import display_path, exception_for_message, expand_path, path_for_message


@contextmanager
def patched_logger(backend):
    """Install ``backend`` as the process logger for the block, then restore it."""
    from bambu_cli import logging_utils

    prev = logging_utils._BACKEND
    set_logger(backend)
    try:
        yield backend
    finally:
        set_logger(prev)


def test_namespace_get_reads_vars_and_falls_back_on_typeerror():
    assert namespace_get(Namespace(serial="SN"), "serial") == "SN"
    assert namespace_get(Namespace(), "missing", "d") == "d"

    class _NoVars:
        __slots__ = ()

    assert namespace_get(_NoVars(), "serial", "fallback") == "fallback"


def test_exit_code_from_system_exit_normalizes_shapes():
    assert exit_code_from_system_exit(SimpleNamespace(exit_code=6)) == 6
    assert exit_code_from_system_exit(SimpleNamespace(code=3)) == 3
    assert exit_code_from_system_exit(SimpleNamespace(code=None)) == EXIT_SUCCESS
    assert exit_code_from_system_exit(SimpleNamespace(code="nope")) == EXIT_COMMAND_ERROR


def test_setup_args_provided_any_setup_field():
    assert setup_args_provided(Namespace()) is False
    assert setup_args_provided(Namespace(printer_ip="1.2.3.4")) is True
    assert setup_args_provided(Namespace(model="P1S")) is True


def test_expand_and_display_path_none_and_home(monkeypatch, tmp_path):
    assert expand_path(None) is None
    assert display_path(None) is None
    assert path_for_message(None) is None

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    import bambu_cli.paths as paths_mod

    monkeypatch.setattr(paths_mod, "_HOME_DIR", str(home))
    monkeypatch.setattr(paths_mod, "_NORM_HOME_DIR", None)
    assert display_path(str(home)) == "~"
    nested = home / "models" / "cube.stl"
    assert display_path(str(nested)).startswith("~")


def test_display_path_does_not_expand_env_vars_while_expand_path_does(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    canary = "inert-canary-value-9f3a"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PLATE_ENV_CANARY", canary)
    import bambu_cli.paths as paths_mod

    monkeypatch.setattr(paths_mod, "_HOME_DIR", str(home))
    monkeypatch.setattr(paths_mod, "_NORM_HOME_DIR", None)

    under_home = str(home / "downloads" / "$PLATE_ENV_CANARY.gcode")
    shown = display_path(under_home)
    assert shown == f"~{paths_mod.os.sep}downloads{paths_mod.os.sep}$PLATE_ENV_CANARY.gcode"
    assert canary not in shown
    assert path_for_message(under_home) == "~/downloads/$PLATE_ENV_CANARY.gcode"

    braced = str(home / "downloads" / "${PLATE_ENV_CANARY}.gcode")
    assert path_for_message(braced) == "~/downloads/${PLATE_ENV_CANARY}.gcode"

    outside_home = str(tmp_path / "out" / "$PLATE_ENV_CANARY.gcode")
    assert display_path(outside_home) == outside_home
    assert canary not in display_path(outside_home)

    # Unexpanded $HOME is not expanded by display_path either
    assert display_path("$HOME/models/cube.stl") == "$HOME/models/cube.stl"

    # Explicit user config / CLI expansion via expand_path still expands ~ and $VAR
    assert paths_mod.os.path.normpath(expand_path("~/config.json")) == str(home / "config.json")
    assert canary in expand_path("$PLATE_ENV_CANARY/config.json")


def test_exception_for_message_compacts_filename_attrs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    import bambu_cli.paths as paths_mod

    paths_mod._HOME_DIR = str(home)
    paths_mod._NORM_HOME_DIR = None
    target = home / "secret.stl"
    err = OSError("cannot open")
    err.filename = str(target)
    compacted = exception_for_message(err)
    assert "secret.stl" in compacted
    assert str(home) not in compacted or compacted.startswith("~") or "~" in compacted


def test_job_support_exit_code_and_last_error():
    assert _exit_code_from_error(SimpleNamespace(exit_code=6)) == 6
    assert _exit_code_from_error(SimpleNamespace(code=2)) == 2
    assert _exit_code_from_error(SimpleNamespace(code=None)) == 0
    assert _exit_code_from_error(SimpleNamespace(code="x")) == EXIT_COMMAND_ERROR

    exc = BambuError("partial", failed_step="status", detail={"missing_keys": ["gcode_state"]})
    payload = _last_error_for("status", exc=exc)
    assert payload["command"] == "status"
    assert payload["failed_step"] == "status"
    assert payload["detail"]["missing_keys"] == ["gcode_state"]


def test_logger_set_reset_and_patched_roundtrip():
    class _Backend:
        def __init__(self):
            self.seen = []

        def error(self, message, **kwargs):
            self.seen.append(message)

    custom = _Backend()
    set_logger(custom)
    try:
        from bambu_cli.logging_utils import logger

        logger.error("one")
        assert custom.seen == ["one"]
    finally:
        reset_logger()

    with patched_logger(custom) as installed:
        assert installed is custom
        from bambu_cli.logging_utils import logger as proxy

        proxy.error("two")
    assert custom.seen[-1] == "two"
