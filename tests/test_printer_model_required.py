"""A missing printer model is never replaced by a default.

Slicing and starting a print refuse with a config error that says how to set
the model. Status, upload and the like keep working without one.
"""

import json
import os

import pytest

from bambu_cli import context
from bambu_cli.cli import build_parser
from bambu_cli.commands.print_cmd import cmd_print
from bambu_cli.constants import EXIT_CONFIG_ERROR
from bambu_cli.context import RuntimeContext, Settings, require_printer_model
from bambu_cli.errors import BambuError, ConfigError
from bambu_cli.job import JobSteps, _run_job
from bambu_cli.printer_models import capabilities_for_model
from bambu_cli.setup_cmd.preflight import _printer_model_check
from bambu_cli.slicer.cmd import cmd_slice
from tests.bambu_test_base import config_ctx, model_context, settings_ctx
from tests.json_contract_base import sliced_3mf_bytes

CUBE = os.path.join(os.path.dirname(__file__), "fixtures", "cube.stl")


def _no_model_context(**overrides):
    return RuntimeContext(settings=Settings(printer_model="", **overrides))


def test_an_empty_config_has_no_model():
    assert Settings.from_config({}).printer_model == ""
    assert Settings.from_config({"model": "  "}).printer_model == ""
    assert Settings().printer_model == ""


def test_a_configured_model_is_resolved():
    assert Settings.from_config({"model": "a1 mini"}).printer_model == "A1M"
    assert Settings.from_config({"printer_model": "P1S"}).printer_model == "P1S"


def test_require_printer_model_names_the_command_to_run():
    with pytest.raises(ConfigError) as caught:
        require_printer_model(Settings(printer_model=""))
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert caught.value.failed_step == "config"
    assert "not set" in str(caught.value)
    assert "plate setup --model <MODEL>" in str(caught.value)


def test_require_printer_model_mentions_the_profile():
    with pytest.raises(ConfigError) as caught:
        require_printer_model(Settings(printer_model=""), printer_name="left")
    assert "plate setup --printer left --model <MODEL>" in str(caught.value)


def test_require_printer_model_refuses_an_unknown_model():
    with pytest.raises(ConfigError, match="'ZZ9'"):
        require_printer_model(Settings(printer_model="ZZ9"))


def test_require_printer_model_returns_the_row():
    assert require_printer_model(Settings(printer_model="P1S")).key == "P1S"


def test_no_model_still_allows_upload_and_monitoring():
    caps = capabilities_for_model("")
    assert caps.can_upload
    assert not caps.can_slice
    assert not caps.can_start_print
    assert "plate setup --model" in caps.print_start_refusal
    assert capabilities_for_model("ZZ9").print_start_refusal


def test_slice_refuses_before_any_work():
    args = build_parser().parse_args(["slice", CUBE])
    with settings_ctx(printer_model=""), pytest.raises(BambuError) as caught:
        cmd_slice(args)
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert caught.value.failed_step == "config"
    assert "plate setup --model" in str(caught.value)


def test_print_refuses_without_a_model():
    args = build_parser().parse_args(["print", "part.gcode.3mf", "--confirm"])
    with pytest.raises(BambuError) as caught:
        cmd_print(args, ctx=_no_model_context())
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert caught.value.failed_step == "config"


def test_print_refuses_an_unknown_model():
    args = build_parser().parse_args(["print", "part.gcode.3mf", "--confirm"])
    with pytest.raises(BambuError) as caught:
        cmd_print(args, ctx=RuntimeContext(settings=Settings(printer_model="ZZ9")))
    assert caught.value.exit_code == EXIT_CONFIG_ERROR


def _job(argv, ctx, steps=None):
    return _run_job(ctx, build_parser().parse_args(["job", *argv, "--json"]), steps or JobSteps())


@pytest.mark.parametrize("flags", [["--dry-run"], []])
def test_job_that_slices_refuses_before_downloading(flags, capsys):
    steps = JobSteps(download=lambda _a: pytest.fail("downloaded without a model"))
    with pytest.raises(BambuError) as caught:
        _job(["https://example.com/model.stl", *flags], _no_model_context(), steps)
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_step"] == "config"
    assert "plate setup --model" in payload["error"]


def test_job_that_would_print_refuses(tmp_path, capsys):
    ready = tmp_path / "ready.gcode"
    ready.write_text("G28\n")
    with pytest.raises(BambuError) as caught:
        _job([str(ready), "--confirm", "--dry-run"], _no_model_context())
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert json.loads(capsys.readouterr().out)["failed_step"] == "config"


def test_job_that_only_uploads_a_printer_ready_file_still_works(tmp_path, capsys):
    ready = tmp_path / "ready.gcode"
    ready.write_text("G28\n")
    _job([str(ready), "--dry-run"], _no_model_context())
    assert json.loads(capsys.readouterr().out)["status"] == "dry_run_local_skipped"


def test_job_with_a_model_is_unaffected(tmp_path, capsys):
    ready = tmp_path / "ready.3mf"
    ready.write_bytes(sliced_3mf_bytes())
    _job([str(ready), "--confirm", "--dry-run"], model_context())
    assert json.loads(capsys.readouterr().out)["status"] == "dry_run_local_skipped"


def test_preflight_and_config_validate_flag_a_missing_model():
    result = _printer_model_check({"printer_ip": "192.0.2.1"})
    assert result["status"] == "error"
    assert "plate setup --model" in result["message"]
    assert _printer_model_check({"model": "P1P"})["status"] == "ok"


def test_config_without_a_model_gives_empty_settings_not_p1p():
    with config_ctx({"printer_ip": "192.0.2.1", "serial": "S1"}):
        assert context.current_settings().printer_model == ""
