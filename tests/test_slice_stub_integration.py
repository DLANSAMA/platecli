"""Hermetic end-to-end slice tests against the fake OrcaSlicer (roadmap C.4).

These tests point ``settings.orca_slicer`` at a real launcher for
``tests/fakes/orca_stub/orca_stub.py`` and give ``cmd_slice`` a real
``profiles_dir`` and a real STL under ``tmp_path``. Nothing is mocked at the
``subprocess`` / ``os.path.exists`` layer, so the whole pipeline runs for real:

    _build_orcaslicer_cmd -> _run_orcaslicer (Popen + stdout pump)
        -> _finalize_slice (returncode + 3MF validation + JSON/error emit)

The point is to kill mutants in ``bambu_cli/slicer/output.py`` (the benign-GL
branch, empty/corrupt/missing output handling, error-line extraction) that the
mock-heavy unit tests could not reach, and to actually execute the real
``_run_orcaslicer`` process loop that unit tests skip via ``# pragma: no cover``.
"""

from __future__ import annotations

import argparse
import json
import os

import pytest

from bambu_cli.errors import BambuError
from bambu_cli.slicer import cmd_slice
from tests.bambu_test_base import settings_ctx
from tests.fakes.orca_stub import build_profiles_dir, make_orca_launcher, write_stl


def _last_json_object(text: str) -> dict:
    """Return the last top-level JSON object in *text*.

    ``emit_json`` / ``emit_json_error`` pretty-print with ``indent=2``, so the
    envelope spans multiple lines; scan for the last balanced ``{...}`` block.
    """
    decoder = json.JSONDecoder()
    last = None
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            idx = brace + 1
            continue
        last = obj
        idx = end
    assert last is not None, f"no JSON object found in output: {text!r}"
    return last


def _slice_args(model_path: str, outdir: str, **overrides) -> argparse.Namespace:
    """A minimal real Namespace for cmd_slice (no MagicMock truthy-attr traps)."""
    ns = argparse.Namespace(
        file=model_path,
        output=outdir,
        quality="standard",
        copies=1,
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=220,
        bed_temp=60,
        filament="PLA Basic",
        json=False,
        threads=None,
        list_settings=False,
    )
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


@pytest.fixture
def orca_env(tmp_path, monkeypatch):
    """Real profiles + STL + fake-slicer launcher wired via settings_ctx.

    Returns a callable ``run(scenario, **stub_env)`` that installs the launcher
    as ``settings.orca_slicer`` and invokes ``cmd_slice`` with the given stub
    scenario, plus the resolved output path and model path.
    """
    # A DISPLAY makes _build_orcaslicer_cmd skip the xvfb-run prefix on Linux so
    # the launcher runs directly. Harmless on macOS/Windows.
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("ORCA_STUB_SCENARIO", raising=False)

    launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "model.stl"))
    outdir = tmp_path / "out"
    outdir.mkdir()
    # cmd_slice derives outfile from the source basename: model.stl -> model_sliced.3mf
    outpath = str(outdir / "model_sliced.3mf")

    def run(scenario: str, args=None, **stub_env):
        monkeypatch.setenv("ORCA_STUB_SCENARIO", scenario)
        for k, v in stub_env.items():
            monkeypatch.setenv(k, str(v))
        ns = args if args is not None else _slice_args(model, str(outdir))
        with settings_ctx(orca_slicer=launcher, profiles_dir=profiles):
            return cmd_slice(ns)

    run.model = model
    run.outdir = str(outdir)
    run.outpath = outpath
    run.profiles = profiles
    run.launcher = launcher
    return run


# --- Success paths -----------------------------------------------------------


def test_success_writes_valid_3mf(orca_env):
    result = orca_env("success")
    assert result == orca_env.outpath
    assert os.path.exists(result)
    import zipfile

    assert zipfile.is_zipfile(result)
    names = set(zipfile.ZipFile(result).namelist())
    assert "[Content_Types].xml" in names
    assert "Metadata/plate_1.gcode" in names


def test_success_emits_json_envelope(orca_env, capsys):
    args = _slice_args(orca_env.model, orca_env.outdir, json=True)
    result = orca_env("success", args=args)
    assert result == orca_env.outpath
    payload = _last_json_object(capsys.readouterr().out)
    assert payload["status"] == "sliced"
    assert payload["command"] == "slice"
    # emit_json compacts $HOME to ~ in every string value and normalizes local
    # path separators to "/"; on Windows CI the pytest tmpdir lives under the
    # user profile, so expect the compacted, forward-slashed form.
    from bambu_cli.paths import json_path
    from bambu_cli.utils import _display_path

    assert payload["path"] == json_path(_display_path(orca_env.outpath))
    assert payload["filename"] == "model_sliced.3mf"
    assert payload["bytes"] > 0
    assert payload["step_converted"] is False
    assert payload["quality"] == "standard"
    assert payload["layer_height"] == "0.20mm"
    assert payload["process_profile"] == "0.20mm Standard @BBL P1P"
    assert payload["filament_profile"] == "Bambu PLA Basic"
    assert result.quality == "standard"
    assert result.layer_height == "0.20mm"
    assert result.process_profile == "0.20mm Standard @BBL P1P"
    assert result.filament_profile == "Bambu PLA Basic"


def test_progress_scenario_still_succeeds(orca_env):
    # Drives the stdout progress-line parsing in _run_orcaslicer with a
    # human-facing (non-json) run so the Rich/progress branch executes.
    result = orca_env("progress")
    assert os.path.exists(result)


def test_garbage_stdout_does_not_break_pump(orca_env):
    # Null bytes / stray \r / no-newline tail must not crash the stdout handler.
    result = orca_env("garbage_stdout")
    assert os.path.exists(result)


# --- Strict --quality normalization and fail-fast validation -----------------


def _add_fine_profile(profiles_dir: str) -> None:
    proc_path = os.path.join(profiles_dir, "process", "0.12mm Fine @BBL P1P.json")
    with open(proc_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "type": "process",
                "name": "0.12mm Fine @BBL P1P",
                "layer_height": "0.12",
                "compatible_printers": ["Bambu Lab P1P 0.4 nozzle"],
            },
            fh,
        )


@pytest.mark.parametrize("quality_value", ["High", "  fine  ", "FINE"])
def test_unrecognized_quality_warns(orca_env, caplog, capsys, quality_value):
    """Case/whitespace variants of high/fine normalize cleanly to 0.12mm Fine with no fallback warning."""
    import logging

    _add_fine_profile(orca_env.profiles)
    args = _slice_args(orca_env.model, orca_env.outdir, quality=quality_value, json=True)
    with caplog.at_level(logging.WARNING, logger="bambu"):
        result = orca_env("success", args=args)
    assert os.path.exists(result)
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert not warned, warned
    payload = _last_json_object(capsys.readouterr().out)
    assert payload["layer_height"] == "0.12mm"
    assert payload["process_profile"] == "0.12mm Fine @BBL P1P"
    assert payload["filament_profile"] == "Bambu PLA Basic"


def test_invalid_quality_fails_fast_without_launching_orca(orca_env, monkeypatch):
    """Truly invalid --quality names fail fast with EXIT_COMMAND_ERROR and suggestions."""
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    launched = False

    def _fail_if_called(*_a, **_k):
        nonlocal launched
        launched = True
        raise AssertionError("OrcaSlicer must not launch on invalid --quality")

    monkeypatch.setattr("bambu_cli.slicer.cmd._run_orcaslicer", _fail_if_called)

    args = _slice_args(orca_env.model, orca_env.outdir, quality="ultra", json=True)
    with pytest.raises(BambuError) as ei:
        orca_env("success", args=args)

    assert not launched
    assert ei.value.exit_code == EXIT_COMMAND_ERROR
    assert ei.value.failed_step == "validate"
    payload = ei.value.to_error_payload("slice")
    assert "draft" in payload["valid_qualities"]
    assert "fine" in payload["valid_qualities"]
    assert "Valid choices:" in payload["error"]

    # Close-match typo includes suggestion in both error message and payload.
    typo_args = _slice_args(orca_env.model, orca_env.outdir, quality="standrd", json=True)
    with pytest.raises(BambuError) as typo_ei:
        orca_env("success", args=typo_args)
    typo_payload = typo_ei.value.to_error_payload("slice")
    assert "standard" in typo_payload["suggestions"]
    assert "Did you mean: standard?" in typo_payload["error"]


def test_filament_miss_reports_close_matches(orca_env, caplog):
    import logging
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    args = _slice_args(orca_env.model, orca_env.outdir, filament="PLA Basik", json=True)
    with caplog.at_level(logging.ERROR, logger="bambu"):
        with pytest.raises(BambuError) as ei:
            orca_env("success", args=args)

    assert ei.value.exit_code == EXIT_COMMAND_ERROR
    assert ei.value.failed_step == "validate"
    payload = ei.value.to_error_payload("slice")
    assert "Bambu PLA Basic" in payload["suggestions"]
    assert "Bambu PLA Basic" in payload["error"]


def test_ambiguous_filament_emits_warning(orca_env, caplog):
    import logging

    fil_dir = os.path.join(orca_env.profiles, "filament")
    with open(os.path.join(fil_dir, "Bambu PLA Matte @base.json"), "w", encoding="utf-8") as fh:
        json.dump({"type": "filament", "name": "Bambu PLA Matte @base", "filament_type": ["PLA"]}, fh)

    args = _slice_args(orca_env.model, orca_env.outdir, filament="PLA")
    with caplog.at_level(logging.WARNING, logger="bambu"):
        result = orca_env("success", args=args)
    assert os.path.exists(result)
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("matched 2 profiles" in m for m in warned), warned


def test_empty_filament_dir_fails_with_config_error_and_no_pla_substitution(orca_env):
    from bambu_cli.constants import EXIT_CONFIG_ERROR

    fil_dir = os.path.join(orca_env.profiles, "filament")
    for entry in os.listdir(fil_dir):
        os.unlink(os.path.join(fil_dir, entry))

    args = _slice_args(orca_env.model, orca_env.outdir, filament="PETG", json=True)
    with pytest.raises(BambuError) as ei:
        orca_env("success", args=args)

    assert ei.value.exit_code == EXIT_CONFIG_ERROR
    assert ei.value.failed_step == "profiles"
    payload = ei.value.to_error_payload("slice")
    assert "PETG" in payload["error"]
    assert "filament" in payload["error"]
    assert "Bambu PLA Basic @base.json" not in payload["error"]


def test_known_quality_does_not_warn(orca_env, caplog):
    import logging

    args = _slice_args(orca_env.model, orca_env.outdir, quality="standard")
    with caplog.at_level(logging.WARNING, logger="bambu"):
        orca_env("success", args=args)
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert not any("Invalid --quality" in m for m in warned), warned


# --- The benign non-zero (headless GL) branch --------------------------------


def test_benign_gl_nonzero_exit_is_treated_as_success(orca_env):
    # returncode != 0 + valid .3mf + GL/thumbnail noise + no real error text
    # => _finalize_slice continues (the hardest-to-mock branch).
    result = orca_env("benign_gl")
    assert result == orca_env.outpath
    assert os.path.exists(result)


def test_real_error_with_gl_noise_is_not_benign(orca_env):
    # GL noise present BUT a real "slicing error" line => must still fail even
    # though a valid .3mf was written. Guards the `not _real_err` condition.
    with pytest.raises(BambuError):
        orca_env("fail_real_gl")


# --- Failure / bad-output paths ----------------------------------------------


def test_nonzero_exit_failure_aborts(orca_env):
    with pytest.raises(BambuError):
        orca_env("fail")


def test_nonzero_exit_failure_json_envelope(orca_env, capsys):
    args = _slice_args(orca_env.model, orca_env.outdir, json=True)
    with pytest.raises(BambuError) as ei:
        orca_env("fail", args=args)
    assert capsys.readouterr().out == ""
    payload = ei.value.to_error_payload("slice")
    assert payload["status"] == "error"
    assert payload["command"] == "slice"
    assert payload["failed_step"] == "slicer"
    assert payload["returncode"] == 1


def test_empty_output_file_aborts_and_is_removed(orca_env):
    with pytest.raises(BambuError):
        orca_env("empty_output")
    # _finalize_slice removes the partial/empty file.
    assert not os.path.exists(orca_env.outpath)


def test_corrupt_output_file_aborts_and_is_removed(orca_env):
    with pytest.raises(BambuError):
        orca_env("corrupt_output")
    assert not os.path.exists(orca_env.outpath)


def test_missing_output_file_aborts(orca_env):
    with pytest.raises(BambuError):
        orca_env("missing_output")
    assert not os.path.exists(orca_env.outpath)


# --- Stale pre-existing output must not be accepted as fresh -----------------


def _write_valid_3mf(path: str) -> None:
    import zipfile

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/plate_1.gcode", "; stale plate\nG28\n")


def test_stale_output_not_written_this_run_is_rejected(orca_env):
    """A valid *_sliced.3mf left by a prior run must be rejected when THIS run
    exits non-zero with only GL noise and writes nothing new — otherwise the
    stale artifact would be reported as a fresh, uploadable slice."""
    # Seed a stale but structurally valid .3mf at the exact output path, with an
    # old mtime so the freshness check has a clear pre-run snapshot to compare.
    _write_valid_3mf(orca_env.outpath)
    old = os.stat(orca_env.outpath)
    os.utime(orca_env.outpath, ns=(old.st_atime_ns - 10_000_000_000, old.st_mtime_ns - 10_000_000_000))

    with pytest.raises(BambuError):
        orca_env("benign_gl_no_write")


def test_stale_output_json_envelope_reports_slicer_failure(orca_env, capsys):
    _write_valid_3mf(orca_env.outpath)
    old = os.stat(orca_env.outpath)
    os.utime(orca_env.outpath, ns=(old.st_atime_ns - 10_000_000_000, old.st_mtime_ns - 10_000_000_000))
    args = _slice_args(orca_env.model, orca_env.outdir, json=True)
    with pytest.raises(BambuError) as ei:
        orca_env("benign_gl_no_write", args=args)
    assert capsys.readouterr().out == ""
    payload = ei.value.to_error_payload("slice")
    assert payload["status"] == "error"
    assert payload["failed_step"] == "slicer"


# --- Timeout -----------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.skipif(os.name == "nt", reason="process-group kill is POSIX-only")
def test_timeout_kills_whole_process_group(orca_env, tmp_path, monkeypatch):
    """On timeout, the fake slicer's spawned child (stand-in for Xvfb/OrcaSlicer
    under xvfb-run) must be killed too — proving start_new_session + os.killpg
    reap the tree instead of orphaning children with proc.kill()."""
    import time as _time

    pidfile = tmp_path / "child.pid"
    child_sleep = 30
    args = _slice_args(orca_env.model, orca_env.outdir, slicer_timeout=1)
    started = _time.monotonic()
    with pytest.raises(BambuError):
        orca_env(
            "spawn_child_then_hang",
            args=args,
            ORCA_STUB_SLEEP=child_sleep,
            ORCA_STUB_CHILD_PIDFILE=str(pidfile),
        )
    elapsed = _time.monotonic() - started
    assert pidfile.exists(), "stub did not record its child PID"
    child_pid = int(pidfile.read_text().strip())
    # Give the SIGKILL a beat to propagate through the group.
    deadline = _time.monotonic() + 3
    while _pid_alive(child_pid) and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert not _pid_alive(child_pid), f"orphaned child {child_pid} survived the timeout kill"
    # Without killpg the child keeps the inherited stdout/stderr pipes open, so the
    # reader threads (and thus _run_orcaslicer) block until the child sleeps out its
    # full duration. Killing the group frees the pipes immediately, so the call
    # returns far sooner than the child's sleep — assert we did not wait it out.
    assert elapsed < child_sleep - 5, (
        f"timeout handling blocked {elapsed:.1f}s (~child sleep); the process group was not killed"
    )


@pytest.mark.skipif(os.name == "nt", reason="process-group kill is POSIX-only")
def test_keyboard_interrupt_kills_whole_process_group(orca_env, tmp_path, monkeypatch):
    """Ctrl-C mid-slice must reap the OrcaSlicer/Xvfb tree, not orphan it. Because
    start_new_session removes the tree from the CLI's foreground group, terminal
    SIGINT no longer reaches it, so _run_orcaslicer must kill the group on
    KeyboardInterrupt (same as on timeout) before re-raising."""
    import time as _time

    import bambu_cli.slicer.orca as orca_mod

    pidfile = tmp_path / "child.pid"
    child_sleep = 30
    real_monotonic = orca_mod.time.monotonic

    def _interrupt_once_child_alive():
        # Fire the interrupt from inside the pump loop, but only after the stub has
        # actually spawned its child (so we prove the running tree gets reaped).
        if pidfile.exists():
            raise KeyboardInterrupt
        return real_monotonic()

    monkeypatch.setattr(orca_mod.time, "monotonic", _interrupt_once_child_alive)

    args = _slice_args(orca_env.model, orca_env.outdir, slicer_timeout=600)
    started = real_monotonic()
    with pytest.raises(KeyboardInterrupt):
        orca_env(
            "spawn_child_then_hang",
            args=args,
            ORCA_STUB_SLEEP=child_sleep,
            ORCA_STUB_CHILD_PIDFILE=str(pidfile),
        )
    elapsed = real_monotonic() - started
    assert pidfile.exists(), "stub did not record its child PID"
    child_pid = int(pidfile.read_text().strip())
    deadline = real_monotonic() + 3
    while _pid_alive(child_pid) and real_monotonic() < deadline:
        _time.sleep(0.05)
    assert not _pid_alive(child_pid), f"orphaned child {child_pid} survived the Ctrl-C kill"
    # If the group were not killed, the inherited pipes would keep _run_orcaslicer
    # blocked until the child slept out its full duration.
    assert elapsed < child_sleep - 5, f"interrupt handling blocked {elapsed:.1f}s; the group was not killed"


def test_hang_hits_slice_timeout(orca_env, monkeypatch):
    # get_slicer_timeout reads args.slicer_timeout; pin it tiny so the stub's
    # sleep trips the real subprocess.TimeoutExpired -> EXIT_TIMEOUT path.
    args = _slice_args(orca_env.model, orca_env.outdir, slicer_timeout=1)
    with pytest.raises(BambuError):
        orca_env("hang", args=args, ORCA_STUB_SLEEP=30)


# --- The DI/launcher seam actually reached the fake binary -------------------


def test_stub_binary_was_actually_invoked(orca_env, tmp_path):
    marker = tmp_path / "invoked.log"
    result = orca_env("success", ORCA_STUB_MARKER=str(marker))
    assert os.path.exists(result)
    assert marker.exists()
    assert marker.read_text().strip() == "success"


# --- Result classification: real errors, plates, stale files ------------------

# What OrcaSlicer 2.3.1 printed for a good slice of a 20 mm cube on a headless
# machine (P1P, then A1). Both runs exited 0 and wrote correct G-code.
REAL_ORCA_NOISE_P1P = (
    "[2026-12-30 16:59:42.783310] [0x00007f1097034140] [trace]   Initializing StaticPrintConfigs\n"
    "[2026-12-30 16:59:42.966844] [0x00007f1097034140] [error]   error_code 65542, description: OSMesa: Library not found\n\n"
    "[2026-12-30 16:59:42.966854] [0x00007f1097034140] [error]   Failed to create GLFW window\n\n"
    "[2026-12-30 16:59:42.967473] [0x00007f1097034140] [error]   Unable to init glew library\n"
    "[2026-12-30 16:59:42.967482] [0x00007f1097034140] [error]   init opengl failed! skip thumbnail generating\n"
)
REAL_ORCA_NOISE_A1 = REAL_ORCA_NOISE_P1P.replace(
    "[error]   error_code",
    "[error]   calc_exclude_triangles:Unable to create exclude triangles\n\n"
    "[2026-12-30 16:59:43.678576] [0x00007f43995fe140] [error]   error_code",
    1,
)


REAL_ORCA_NOISE_NO_WAYLAND = REAL_ORCA_NOISE_P1P.replace(
    "error_code 65542, description: OSMesa: Library not found",
    "error_code 65544, description: Wayland: Failed to connect to display",
)


@pytest.mark.parametrize(
    "noise",
    [REAL_ORCA_NOISE_P1P, REAL_ORCA_NOISE_A1, REAL_ORCA_NOISE_NO_WAYLAND],
    ids=["p1p", "a1", "no-wayland"],
)
def test_real_orca_headless_noise_does_not_fail_a_good_slice(orca_env, noise):
    result = orca_env("success", ORCA_STUB_STDERR=noise)
    assert os.path.isfile(str(result))


def test_an_error_level_line_fails_the_slice_even_though_the_output_exists(orca_env):
    from bambu_cli.errors import SliceError

    noise = (
        REAL_ORCA_NOISE_A1
        + "[2026-12-30 16:59:44.000000] [0x1] [error]   Failed to slice plate 1: object is too tall\n"
    )
    with pytest.raises(SliceError) as ei:
        orca_env("success", ORCA_STUB_STDERR=noise)
    assert ei.value.extra["slicer_output"] == ["Failed to slice plate 1: object is too tall"]
    assert not os.path.exists(orca_env.outpath)


def test_a_failed_run_over_an_old_output_reports_the_slicer_error_not_a_stale_file(orca_env):
    from bambu_cli.errors import SliceError

    _write_valid_3mf(orca_env.outpath)
    old = os.stat(orca_env.outpath)
    os.utime(orca_env.outpath, ns=(old.st_atime_ns - 10_000_000_000, old.st_mtime_ns - 10_000_000_000))
    with pytest.raises(SliceError) as ei:
        orca_env("fail")
    assert "stale" not in str(ei.value)
    assert ei.value.extra["slicer_output"] == ["nothing to be sliced, please check your model"]
    assert os.path.exists(orca_env.outpath)  # the earlier good output is left alone


@pytest.mark.parametrize("scenario", ["model_only_output", "empty_plate_output"])
def test_a_3mf_without_sliced_gcode_is_not_a_slice(orca_env, scenario):
    from bambu_cli.errors import FileError

    with pytest.raises(FileError) as ei:
        orca_env(scenario)
    assert "corrupt or incomplete" in str(ei.value)
    assert not os.path.exists(orca_env.outpath)


def test_a_reported_error_is_not_hidden_by_a_corrupt_file_over_an_old_output(orca_env):
    from bambu_cli.errors import SliceError

    _write_valid_3mf(orca_env.outpath)
    old = os.stat(orca_env.outpath)
    os.utime(orca_env.outpath, ns=(old.st_atime_ns - 10_000_000_000, old.st_mtime_ns - 10_000_000_000))
    with pytest.raises(SliceError) as ei:
        orca_env("corrupt_output", ORCA_STUB_STDERR="[error] Failed to slice plate 1")
    assert ei.value.extra["slicer_output"] == ["Failed to slice plate 1"]


# --- --copies that spill onto more than one plate ------------------------------


def test_copies_that_do_not_fit_one_plate_are_called_out(orca_env, caplog):
    import logging

    args = _slice_args(orca_env.model, orca_env.outdir, copies=6)
    with caplog.at_level(logging.WARNING, logger="bambu"):
        result = orca_env("two_plates", args=args)
    assert os.path.exists(result)
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("6 copies do not fit on one plate" in m and "2 plates" in m for m in warned), warned


def test_copies_on_one_plate_do_not_warn(orca_env, caplog):
    import logging

    args = _slice_args(orca_env.model, orca_env.outdir, copies=3)
    with caplog.at_level(logging.WARNING, logger="bambu"):
        orca_env("success", args=args)
    assert not [r for r in caplog.records if "do not fit" in r.getMessage()]


def test_one_copy_on_two_plates_is_left_alone(orca_env, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="bambu"):
        orca_env("two_plates")
    assert not [r for r in caplog.records if "do not fit" in r.getMessage()]
