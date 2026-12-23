"""State-machine tests for the ``plate go`` wizard (bambu_cli.interactive.session).

Prompts are scripted through an injected fake (``ScriptedPrompts``); pipeline
collaborators are injected through ``GoSteps`` — no TTY, no printer, no network,
no real slicer. This is exactly why the prompt layer and the steps are injectable.
"""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
from dataclasses import replace

import pytest

from bambu_cli import context as _context  # noqa: E402
from bambu_cli import utils  # noqa: E402
from bambu_cli.context import RuntimeContext, Settings  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.interactive import prompts as prompts_mod  # noqa: E402
from bambu_cli.interactive.session import GoDeps, GoSteps, cmd_go  # noqa: E402

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class ScriptedPrompts:
    """A prompt layer that replays a scripted list of answers.

    Each ``text`` / ``choice`` / ``confirm`` call pops the next scripted answer.
    A scripted value of ``prompts_mod.CANCELLED`` simulates Ctrl-C / EOF at that
    prompt. Running out of scripted answers is a test bug and raises loudly.
    """

    def __init__(self, answers):
        self._answers = list(answers)
        self.printed = []
        self.asked = []

    def _next(self, label):
        self.asked.append(label)
        if not self._answers:
            raise AssertionError(f"ScriptedPrompts ran out of answers at '{label}'")
        return self._answers.pop(0)

    def text(self, message, *, default=None):
        return self._next(f"text:{message}")

    def choice(self, message, choices, *, default=None):
        return self._next(f"choice:{message}")

    def confirm(self, message, *, default=False):
        return self._next(f"confirm:{message}")

    def print(self, message=""):
        self.printed.append(message)

class Recorder:
    """A callable that records the namespace it was called with and returns a value."""

    def __init__(self, return_value=None, raises=None):
        self.calls = []
        self.return_value = return_value
        self.raises = raises

    def __call__(self, ns=None, **kwargs):
        self.calls.append(ns)
        if self.raises is not None:
            raise self.raises
        return self.return_value

@pytest.fixture(autouse=True)
def _tty(monkeypatch):
    """cmd_go requires a TTY; pretend stdin is one for the state-machine tests."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    yield

@pytest.fixture(autouse=True)
def _reset_context():
    """Isolate the process-wide RuntimeContext between tests."""
    saved = _context.get_current()
    yield
    _context.set_current(saved)
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    utils._LAST_DOWNLOAD_PAYLOAD = None

def _install_ready_settings(tmp_path, **overrides):
    """Install a RuntimeContext whose preflight passes: real orca exe + profiles dir."""
    orca = tmp_path / "orca"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(orca, 0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True)
    settings = Settings(
        printer_ip="192.168.1.23",
        printer_model="P1S",
        nozzle_size="0.4",
        orca_slicer=str(orca),
        profiles_dir=str(profiles),
    )
    settings = replace(settings, **overrides)
    _context.set_current(RuntimeContext(settings=settings))
    return settings

def _make_stl(tmp_path, name="cube.stl"):
    p = tmp_path / name
    p.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    return str(p)

def _sliced_3mf(tmp_path, name="cube.gcode.3mf"):
    """A minimal sliced .3mf carrying a parseable slice_info.config estimate."""
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config>'
            '<metadata key="prediction" value="6120"/>'
            '<metadata key="weight" value="13.05"/>'
            "</config>",
        )
    return str(p)

def _make_zip(tmp_path, member="model.stl", name="bundle.zip"):
    """A local .zip carrying one sliceable model member."""
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(member, "solid cube\nendsolid cube\n")
    return str(p)

def _args(**overrides):
    ns = argparse.Namespace(cmd="go", source=None, json=False, sim=False)
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns

# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_happy_path_calls_download_slice_job_in_order(tmp_path, monkeypatch):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    download = Recorder(return_value=stl)
    slicer = Recorder(return_value=sliced)
    job = Recorder(return_value=sliced)
    steps = GoSteps(download=download, slice=slicer, job=job)

    prompts = ScriptedPrompts(
        [
            "https://example.com/cube.stl",  # step 1 source
            True,  # step 2 print on this printer?
            "PLA",  # step 3 material
            "standard",  # step 4 quality
            False,  # step 5 supports
            "print",  # step 7 preview action
        ]
    )
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert len(download.calls) == 1
    assert download.calls[0].url == "https://example.com/cube.stl"
    assert len(slicer.calls) == 1
    # slice namespace derives from the PLA/standard preset
    assert slicer.calls[0].filament == "Bambu PLA Basic @base"
    assert slicer.calls[0].quality == "standard"
    assert len(job.calls) == 1
    # The final print job runs on the SLICED file with confirm=True.
    assert job.calls[0].source == sliced
    assert job.calls[0].confirm is True
    assert any("Printing" in m for m in prompts.printed)

def test_local_file_source_skips_download(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    download = Recorder(return_value=None)
    slicer = Recorder(return_value=sliced)
    job = Recorder(return_value=sliced)
    steps = GoSteps(download=download, slice=slicer, job=job)

    prompts = ScriptedPrompts([stl, True, "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert download.calls == []  # local path: no download
    assert len(slicer.calls) == 1
    assert len(job.calls) == 1

def test_positional_source_skips_first_prompt(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced), job=Recorder())
    prompts = ScriptedPrompts([True, "PLA", "standard", False, "print"])
    cmd_go(_args(source=stl), GoDeps(prompts=prompts, steps=steps))
    # No 'text:' prompt was issued because the positional was used.
    assert not any(a.startswith("text:") for a in prompts.asked)

# ---------------------------------------------------------------------------
# Confirm gate (SABOTAGE-VERIFIED)
# ---------------------------------------------------------------------------

def test_decline_at_confirm_offers_upload_only(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=sliced), job=job)

    prompts = ScriptedPrompts(
        [
            "https://example.com/cube.stl",
            True,  # printer
            "PLA",
            "standard",
            False,  # supports
            "upload",  # preview action -> upload only
        ]
    )
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    # Upload-only path: job is still called, but with confirm=False (no print).
    assert len(job.calls) == 1
    assert job.calls[0].confirm is False

def test_decline_both_calls_nothing_and_keeps_file(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=sliced), job=job)

    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "cancel"])
    monkeypatch_cwd = tmp_path / "cwd"
    monkeypatch_cwd.mkdir()
    old = os.getcwd()
    os.chdir(monkeypatch_cwd)
    try:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    finally:
        os.chdir(old)

    assert job.calls == []  # nothing sent
    assert any("Nothing sent" in m for m in prompts.printed)

# ---------------------------------------------------------------------------
# Cancellation (Ctrl-C / EOF) at each prompt -> exit 5
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "script",
    [
        [prompts_mod.CANCELLED],  # cancel at source
        ["https://x.com/cube.stl", prompts_mod.CANCELLED],  # cancel at printer
        ["https://x.com/cube.stl", True, prompts_mod.CANCELLED],  # material
        ["https://x.com/cube.stl", True, "PLA", prompts_mod.CANCELLED],  # quality
        ["https://x.com/cube.stl", True, "PLA", "standard", prompts_mod.CANCELLED],  # supports
        # cancel at the final confirm (after download+slice)
        ["https://x.com/cube.stl", True, "PLA", "standard", False, prompts_mod.CANCELLED],
    ],
)
def test_cancel_at_each_step_exits_5(tmp_path, script, capsys):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(
        download=Recorder(return_value=_make_stl(tmp_path)),
        slice=Recorder(return_value=sliced),
        job=Recorder(return_value=sliced),
    )
    prompts = ScriptedPrompts(script)
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 5
    assert "cancelled" in capsys.readouterr().err.lower()

# ---------------------------------------------------------------------------
# Preflight: unconfigured printer -> setup offer
# ---------------------------------------------------------------------------

def test_unconfigured_printer_offers_setup(tmp_path):
    # Start unconfigured (printer_ip == sentinel); setup "fixes" it.
    configured = _install_ready_settings(tmp_path)
    _context.set_current(RuntimeContext(settings=replace(configured, printer_ip="0.0.0.0")))

    setup = Recorder()
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(
        setup=setup,
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=sliced),
        job=Recorder(return_value=sliced),
    )

    # After setup runs, make load_config install a configured context.
    import bambu_cli.config as config_mod

    def fake_load_config(**kwargs):
        _context.set_current(RuntimeContext(settings=configured))

    prompts = ScriptedPrompts(
        [
            True,  # "Run setup now?" -> yes
            stl,  # source
            True,  # printer
            "PLA",
            "standard",
            False,
            "print",  # preview action
        ]
    )
    import unittest.mock as m

    with m.patch.object(config_mod, "load_config", fake_load_config):
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert len(setup.calls) == 1

def test_decline_setup_exits_config_error(tmp_path):
    configured = _install_ready_settings(tmp_path)
    _context.set_current(RuntimeContext(settings=replace(configured, printer_ip="0.0.0.0")))
    steps = GoSteps(setup=Recorder(), download=Recorder(), slice=Recorder(), job=Recorder())
    prompts = ScriptedPrompts([False])  # "Run setup now?" -> no
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 1

# ---------------------------------------------------------------------------
# Deferred slicer check: pre-sliced works; local STL fails right after source
# ---------------------------------------------------------------------------

def test_missing_slicer_local_stl_aborts_right_after_source(tmp_path):
    configured = _install_ready_settings(tmp_path)
    _context.set_current(RuntimeContext(settings=replace(configured, orca_slicer="/no/such/orca")))
    stl = _make_stl(tmp_path)
    prompts = ScriptedPrompts([stl])  # must not ask printer/material/quality/supports
    steps = GoSteps(download=Recorder(), slice=Recorder(), job=Recorder())
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 1
    assert "OrcaSlicer" in str(ei.value)
    assert len(prompts.asked) == 1
    assert prompts.asked[0].startswith("text:")


def test_missing_slicer_local_presliced_gcode_and_3mf_complete(tmp_path):
    configured = _install_ready_settings(tmp_path)
    _context.set_current(RuntimeContext(settings=replace(configured, orca_slicer="/no/such/orca")))

    gcode = tmp_path / "benchy.gcode"
    gcode.write_text("; gcode\nG28\n", encoding="utf-8")
    presliced_3mf = _sliced_3mf(tmp_path, name="benchy.gcode.3mf")

    for path in (str(gcode), presliced_3mf):
        slicer = Recorder()
        job = Recorder()
        steps = GoSteps(download=Recorder(), slice=slicer, job=job)
        prompts = ScriptedPrompts([path, True, "PLA", "standard", False, "print"])
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
        assert slicer.calls == []
        assert len(job.calls) == 1
        assert job.calls[0].source == path
        assert job.calls[0].confirm is True


def test_missing_slicer_url_resolving_to_stl_aborts_before_slicing(tmp_path):
    configured = _install_ready_settings(tmp_path)
    _context.set_current(RuntimeContext(settings=replace(configured, orca_slicer="/no/such/orca")))
    stl = _make_stl(tmp_path)
    slicer = Recorder()
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=Recorder())
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False])
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 1
    assert "OrcaSlicer" in str(ei.value)
    assert slicer.calls == []


def test_missing_slicer_zip_with_presliced_3mf_completes(tmp_path):
    configured = _install_ready_settings(tmp_path)
    _context.set_current(RuntimeContext(settings=replace(configured, orca_slicer="/no/such/orca")))
    inner = _sliced_3mf(tmp_path, name="inner.gcode.3mf")
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.write(inner, arcname="inner.gcode.3mf")
    slicer = Recorder()
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=slicer, job=job)
    prompts = ScriptedPrompts([str(bundle), True, "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert slicer.calls == []
    assert len(job.calls) == 1
    assert job.calls[0].confirm is True

# ---------------------------------------------------------------------------
# Bad URL re-prompt x3 -> exit 3
# ---------------------------------------------------------------------------

def test_bad_url_reprompt_three_times_exits_3(tmp_path):
    _install_ready_settings(tmp_path)
    prompts = ScriptedPrompts(
        [
            "ftp://bad/scheme",  # invalid scheme (not http/https)
            "also://bad",
            "still://bad",
        ]
    )
    steps = GoSteps(download=Recorder(), slice=Recorder(), job=Recorder())
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 3
    # exactly 3 source prompts were issued
    assert sum(1 for a in prompts.asked if a.startswith("text:")) == 3

# ---------------------------------------------------------------------------
# --sim end-to-end reaching "printed" through the injected prompt layer
# ---------------------------------------------------------------------------

def test_sim_flag_propagates_to_job_namespace(tmp_path):
    """Under --sim the fake job step must receive sim=True and confirm=True."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    printed = {"value": False}

    def fake_job(ns=None, **kwargs):
        # Emulate the real job pipeline reaching a print under sim.
        assert ns.confirm is True
        assert ns.sim is True
        printed["value"] = True

    steps = GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=sliced),
        job=fake_job,
    )
    prompts = ScriptedPrompts([stl, True, "PLA", "standard", False, "print"])
    cmd_go(_args(sim=True), GoDeps(prompts=prompts, steps=steps))
    assert printed["value"] is True

def test_pipeline_runs_download_then_slice_then_job_in_order(tmp_path):
    """A shared sequence log proves download -> slice -> job happen in that order."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    sequence = []

    def rec(label, value):
        def _run(ns=None, **kwargs):
            sequence.append(label)
            return value

        return _run

    steps = GoSteps(
        download=rec("download", stl),
        slice=rec("slice", sliced),
        job=rec("job", sliced),
    )
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert sequence == ["download", "slice", "job"]

def test_happy_path_carries_temps_into_slice_namespace(tmp_path):
    """The PLA preset temps (220/60->55) reach the slice namespace, not just filament/quality."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=Recorder(return_value=sliced))
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    slice_ns = slicer.calls[0]
    assert slice_ns.nozzle_temp == 220
    assert slice_ns.bed_temp == 55

def test_true_sim_e2e_reaches_printed_through_real_cmd_job(tmp_path):
    """TRUE end-to-end: real cmd_job under ctx.simulation, only the slicer faked.

    The wizard feeds cmd_job a valid minimal sliced .3mf; under the installed
    simulation context the real upload+print steps run against the simulated
    printer and reach "printed" without raising.
    """
    from bambu_cli.commands import cmd_job

    # Install a simulation context exactly as cli.main() would for `--sim`.
    configured = _install_ready_settings(tmp_path)
    sim_ctx = RuntimeContext(settings=replace(configured, serial="SIM123"), simulation=True)
    _context.set_current(sim_ctx)

    stl = _make_stl(tmp_path)

    def fake_slice(ns=None, **kwargs):
        # Produce a valid minimal sliced .3mf (the way test_slicer_estimate builds them).
        out = os.path.join(ns.output, "cube.gcode.3mf")
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><metadata key="prediction" value="600"/><metadata key="weight" value="10"/></config>',
            )
            zf.writestr("Metadata/plate_1.gcode", "; sliced\nG28\n")
        return out

    steps = GoSteps(download=Recorder(return_value=stl), slice=fake_slice, job=cmd_job)
    prompts = ScriptedPrompts([stl, True, "PLA", "standard", False, "print"])

    # Reaching here without raising means real cmd_job uploaded + printed under sim.
    cmd_go(_args(sim=True), GoDeps(prompts=prompts, steps=steps))
    assert any("Printing" in m for m in prompts.printed)

# ---------------------------------------------------------------------------
# --json + non-TTY behavior
# ---------------------------------------------------------------------------

def test_json_mode_emits_error_envelope_and_exits_5(tmp_path, capsys):
    _install_ready_settings(tmp_path)
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(json=True))
    assert ei.value.exit_code == 5
    assert ei.value.failed_step == "parse"
    assert capsys.readouterr().out == ""
    payload = ei.value.to_error_payload("go")
    assert payload["status"] == "error"
    assert payload["command"] == "go"
    assert payload["exit_code"] == 5
    assert payload["failed_step"] == "parse"

def test_non_tty_stdin_aborts_exit_5(tmp_path, monkeypatch):
    _install_ready_settings(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(BambuError) as ei:
        cmd_go(_args())
    assert ei.value.exit_code == 5
    assert "interactive" in str(ei.value)

# ---------------------------------------------------------------------------
# CLI-level routing: `plate go` reaches the handler past the DNS/network gate,
# and `plate go --json` errors out (exit 5) even with an unconfigured printer.
# ---------------------------------------------------------------------------

def test_cli_go_json_exits_5_even_unconfigured(monkeypatch, tmp_path, capsys):
    from bambu_cli.cli import main

    monkeypatch.setattr(sys, "argv", ["plate", "--json", "go"])
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 5
    import json as _json

    payload = _json.loads(capsys.readouterr().out)
    assert payload["command"] == "go"
    assert payload["failed_step"] == "parse"

def test_cli_go_non_tty_exits_5(monkeypatch, tmp_path):
    from bambu_cli.cli import main

    monkeypatch.setattr(sys, "argv", ["plate", "go"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 5

# ---------------------------------------------------------------------------
# BLOCKER regression: a local .zip must be extracted and sliced with the user's
# preset, NOT fall to the printer-ready branch and print at PLA defaults.
# ---------------------------------------------------------------------------

def test_local_zip_extracts_and_slices_with_chosen_material(tmp_path):
    """User picks PETG + a local .zip: the SLICE namespace must carry PETG/255/70.

    Before the fix the .zip fell to the printer-ready branch and cmd_job later
    re-sliced the extracted model at the PLA argparse defaults (220/60),
    discarding the chosen material (plan section 11 Q3 printer-safety bug).
    """
    _install_ready_settings(tmp_path)
    zip_path = _make_zip(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    slicer = Recorder(return_value=sliced)
    job = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(return_value=None), slice=slicer, job=job)

    prompts = ScriptedPrompts([zip_path, True, "PETG", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    # The zip was extracted and its model fed to the slicer with the PETG preset.
    assert len(slicer.calls) == 1
    slice_ns = slicer.calls[0]
    assert slice_ns.filament == "Bambu PETG Basic @base"
    assert slice_ns.nozzle_temp == 255
    assert slice_ns.bed_temp == 70
    # The sliced model member (an .stl), not the .zip, went to the slicer.
    assert slice_ns.file.endswith(".stl")
    # The job runs on the SLICED .3mf, never the raw zip.
    assert job.calls[0].source == sliced

def test_local_zip_without_model_member_aborts(tmp_path):
    """A .zip with no supported member fails cleanly before any print."""
    _install_ready_settings(tmp_path)
    p = tmp_path / "empty.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("readme.txt", "no model here")
    job = Recorder()
    steps = GoSteps(download=Recorder(return_value=None), slice=Recorder(), job=job)
    prompts = ScriptedPrompts([str(p), True, "PETG", "standard", False, True])
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 3
    assert job.calls == []

# ---------------------------------------------------------------------------
# MAJOR regression: decline-both must not relocate / overwrite a user's own
# pre-sliced file. Only files inside our temp workdir get moved into cwd.
# ---------------------------------------------------------------------------

def test_decline_both_leaves_user_presliced_file_in_place(tmp_path):
    """A user-supplied local .3mf (never in the workdir) stays exactly where it is."""
    _install_ready_settings(tmp_path)
    user_dir = tmp_path / "mystuff"
    user_dir.mkdir()
    user_file = _sliced_3mf(user_dir, name="mine.gcode.3mf")

    # Local pre-sliced source: no download, no slice (printer-ready branch).
    steps = GoSteps(download=Recorder(return_value=None), slice=Recorder(), job=Recorder())
    prompts = ScriptedPrompts([user_file, True, "PLA", "standard", False, "cancel"])

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    old = os.getcwd()
    os.chdir(cwd)
    try:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    finally:
        os.chdir(old)

    # The user's file was NOT moved and no copy landed in cwd.
    assert os.path.exists(user_file)
    assert not os.path.exists(cwd / "mine.gcode.3mf")
    assert any("Nothing sent" in m for m in prompts.printed)

def test_decline_both_relocates_workdir_file_without_clobbering(tmp_path):
    """Saving a file inside the temp workdir moves it to cwd, never overwriting a same-named file."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    # A pre-existing same-named file in cwd that must survive untouched.
    preexisting = cwd / "cube.gcode.3mf"
    preexisting.write_bytes(b"USER-ORIGINAL")

    def fake_slice(ns=None, **kwargs):
        # Produce the sliced file INSIDE the workdir (as the real slicer does).
        out = os.path.join(ns.output, "cube.gcode.3mf")
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><metadata key="prediction" value="600"/><metadata key="weight" value="10"/></config>',
            )
        return out

    steps = GoSteps(download=Recorder(return_value=stl), slice=fake_slice, job=Recorder())
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "save"])

    old = os.getcwd()
    os.chdir(cwd)
    try:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    finally:
        os.chdir(old)

    # The original cwd file is untouched; the kept file landed under a -N name.
    assert preexisting.read_bytes() == b"USER-ORIGINAL"
    kept_line = next(m for m in prompts.printed if "kept at" in m)
    assert "cube.gcode-1.3mf" in kept_line
    assert os.path.exists(cwd / "cube.gcode-1.3mf")

# ---------------------------------------------------------------------------
# MINOR regression: pre-sliced source flags "material settings not applied".
# ---------------------------------------------------------------------------

def test_presliced_source_preview_notes_material_not_applied(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    steps = GoSteps(download=Recorder(return_value=None), slice=Recorder(), job=Recorder(return_value=presliced))
    prompts = ScriptedPrompts([presliced, True, "PETG", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert any("pre-sliced — material settings not applied" in m for m in prompts.printed)
    # And it does NOT claim the chosen PETG applied.
    assert not any("Material   PETG" in m for m in prompts.printed)

def test_leading_dash_source_rejected_without_argparse_exit(tmp_path):
    """A local file named '-foo.stl' is rejected as a source, not detonated in argparse."""
    _install_ready_settings(tmp_path)
    # Three bad (dash) attempts -> exit 3 via the normal re-prompt path, never SystemExit.
    prompts = ScriptedPrompts(["-foo.stl", "-bar.stl", "-baz.stl"])
    steps = GoSteps(download=Recorder(), slice=Recorder(), job=Recorder())
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 3

# Phase 3: AMS-aware material default (through the injected ams_material seam)
# ---------------------------------------------------------------------------

def test_ams_detected_material_becomes_default(tmp_path):
    """A loaded AMS material matching a preset key is offered as the prompt default."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    seen_defaults = {}

    class RecordingPrompts(ScriptedPrompts):
        def choice(self, message, choices, *, default=None):
            seen_defaults[message] = default
            return super().choice(message, choices, default=default)

    steps = GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=sliced),
        job=Recorder(return_value=sliced),
        ams_material=lambda args: "PETG",  # detected material
    )
    prompts = RecordingPrompts(["https://example.com/cube.stl", True, "PETG", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert seen_defaults["Material"] == "PETG"  # AMS detection drove the default
    # The "(detected in AMS)" note appears on the PETG line, not PLA.
    assert any("PETG —" in m and "detected in AMS" in m for m in prompts.printed)
    assert not any("PLA —" in m and "detected in AMS" in m for m in prompts.printed)

def test_ams_detection_failure_falls_back_to_pla(tmp_path):
    """When the reader returns None (any failure), the step falls back to PLA."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    seen_defaults = {}

    class RecordingPrompts(ScriptedPrompts):
        def choice(self, message, choices, *, default=None):
            seen_defaults[message] = default
            return super().choice(message, choices, default=default)

    steps = GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=sliced),
        job=Recorder(return_value=sliced),
        ams_material=lambda args: None,  # MQTT error / timeout / no AMS -> None
    )
    prompts = RecordingPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert seen_defaults["Material"] == "PLA"
    assert not any("detected in AMS" in m for m in prompts.printed)

def test_ams_unknown_material_falls_back_to_pla(tmp_path):
    """A loaded material with no matching preset key falls back to PLA."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    seen_defaults = {}

    class RecordingPrompts(ScriptedPrompts):
        def choice(self, message, choices, *, default=None):
            seen_defaults[message] = default
            return super().choice(message, choices, default=default)

    steps = GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=sliced),
        job=Recorder(return_value=sliced),
        ams_material=lambda args: None,  # PLA-CF etc. resolves to None upstream
    )
    prompts = RecordingPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert seen_defaults["Material"] == "PLA"

def test_read_loaded_ams_material_matches_sim_active_slot(tmp_path, monkeypatch):
    """The real reader resolves the sim printer's active tray (slot 0 = PLA)."""
    from bambu_cli.interactive.session import _read_loaded_ams_material

    settings = _install_ready_settings(tmp_path)
    # Install a simulation context: the reader reads simulation off the installed
    # RuntimeContext (via for_request), and under --sim the fake status reports
    # tray_now "0" -> PLA in slot 0.
    _context.set_current(RuntimeContext(settings=settings, simulation=True))
    assert _read_loaded_ams_material(_args(sim=True)) == "PLA"

def test_read_loaded_ams_material_swallows_errors(tmp_path, monkeypatch):
    """The reader NEVER raises: a failing printer.status() yields None."""
    from bambu_cli.interactive.session import _read_loaded_ams_material

    _install_ready_settings(tmp_path)

    class BoomPrinter:
        def status(self):
            raise RuntimeError("mqtt down")

    monkeypatch.setattr("bambu_cli.context.RuntimeContext.printer", lambda self: BoomPrinter())
    assert _read_loaded_ams_material(_args()) is None

def test_match_material_preset_maps_known_and_unknown():
    from bambu_cli.interactive.session import _match_material_preset

    assert _match_material_preset("pla") == "PLA"
    assert _match_material_preset("PETG") == "PETG"
    assert _match_material_preset(" abs ") == "ABS"
    assert _match_material_preset("PLA-CF") is None
    assert _match_material_preset(None) is None
    assert _match_material_preset("") is None

# ---------------------------------------------------------------------------
# Phase 3: bare `plate` -> wizard on a TTY, help + exit 5 otherwise
# ---------------------------------------------------------------------------

def _bare_plate_setup(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["plate"])
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)

def test_bare_plate_tty_launches_wizard(monkeypatch, tmp_path):
    from bambu_cli import commands as commands_mod
    from bambu_cli.cli import main

    _bare_plate_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    called = {}

    def fake_cmd_go(args):
        called["cmd"] = getattr(args, "cmd", None)

    monkeypatch.setattr(commands_mod, "cmd_go", fake_cmd_go)
    main()  # returns cleanly; the wizard handler ran instead of help
    assert called["cmd"] == "go"

def test_bare_plate_non_tty_prints_first_run_text_and_exits_5(monkeypatch, tmp_path, capsys):
    from bambu_cli import commands as commands_mod
    from bambu_cli.cli import main

    _bare_plate_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def boom(args):  # the wizard must NOT run on a non-TTY
        raise AssertionError("wizard launched on non-TTY stdin")

    monkeypatch.setattr(commands_mod, "cmd_go", boom)
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 5
    captured = capsys.readouterr()
    assert captured.out == ""  # still a usage error for scripts: stdout untouched
    # The short person path, not the argparse dump.
    assert "plate setup" in captured.err and "plate go" in captured.err
    assert "positional arguments" not in captured.err

def test_bare_plate_tty_stdin_but_redirected_stdout_prints_help(monkeypatch, tmp_path):
    """A TTY stdin with a redirected stdout is a script pattern -> keep help path."""
    from bambu_cli import commands as commands_mod
    from bambu_cli.cli import main

    _bare_plate_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)

    monkeypatch.setattr(commands_mod, "cmd_go", lambda args: (_ for _ in ()).throw(AssertionError()))
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 5

def test_bare_plate_json_forces_help_path(monkeypatch, tmp_path):
    """Bare `plate --json` must NOT launch the wizard (machine-use flag)."""
    from bambu_cli import commands as commands_mod
    from bambu_cli.cli import main

    monkeypatch.setattr(sys, "argv", ["plate", "--json"])
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    monkeypatch.setattr(commands_mod, "cmd_go", lambda args: (_ for _ in ()).throw(AssertionError()))
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 5  # the existing bare `plate --json` error envelope path

def test_bare_plate_wizard_bambu_error_exits_with_its_code(monkeypatch, tmp_path):
    """A BambuError from the bare-plate wizard is handled -> exit with its code."""
    from bambu_cli import commands as commands_mod
    from bambu_cli.cli import main

    _bare_plate_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def raise_bambu(args):
        raise BambuError("boom", exit_code=3, failed_step="validate")

    monkeypatch.setattr(commands_mod, "cmd_go", raise_bambu)
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 3

def test_bare_plate_wizard_ctrl_c_exits_5(monkeypatch, tmp_path):
    """Ctrl-C bubbling from the bare-plate wizard exits 5 with a cancel message."""
    from bambu_cli import commands as commands_mod
    from bambu_cli.cli import main

    _bare_plate_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def raise_ctrl_c(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(commands_mod, "cmd_go", raise_ctrl_c)
    with pytest.raises(SystemExit) as ei:
        main()
    assert ei.value.code == 5

def test_help_epilog_advertises_go(capsys):
    from bambu_cli.cli import build_parser

    build_parser().print_help()
    out = capsys.readouterr().out
    assert "plate go" in out
    assert "walks you through printing from a URL" in out


# ---------------------------------------------------------------------------
# The AMS is read again right before the print starts (2026-11-05 audit, S-2)
# ---------------------------------------------------------------------------


def _ams_readings(*readings):
    """An ams_material seam reporting each ``(material, slot)`` in turn, then the last again."""
    calls = {"n": 0}

    def detector(args, on_active_slot=None):
        material, slot = readings[min(calls["n"], len(readings) - 1)]
        calls["n"] += 1
        if slot is not None:
            on_active_slot(slot)
        return material

    detector.calls = calls
    return detector


def _go_with_ams(tmp_path, detector, start=True):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder(return_value=None)
    steps = GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=_sliced_3mf(tmp_path)),
        job=job,
        ams_material=detector,
    )
    answers = [stl, True, "PETG", "standard", False, "print" if start else "upload"]
    prompts = ScriptedPrompts(answers)
    return job, prompts, lambda: cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))


def test_print_is_refused_when_the_ams_changed_after_prepare(tmp_path):
    job, prompts, run = _go_with_ams(tmp_path, _ams_readings(("PETG", 1), ("PLA", 1)))
    with pytest.raises(BambuError) as ei:
        run()
    assert ei.value.exit_code == 4
    assert job.calls == [], "the print was sent although the AMS no longer matched"
    assert "it had PETG in AMS A2, now PLA in AMS A2" in str(ei.value)
    assert any("The print was not started" in m and "kept at" in m for m in prompts.printed)


def test_print_is_refused_when_the_ams_cannot_be_read_again(tmp_path):
    job, _prompts, run = _go_with_ams(tmp_path, _ams_readings(("PETG", 1), (None, None)))
    with pytest.raises(BambuError) as ei:
        run()
    assert job.calls == []
    assert "Could not confirm that PETG in AMS A2" in str(ei.value)


def test_print_goes_ahead_when_the_ams_is_unchanged(tmp_path):
    detector = _ams_readings(("PETG", 1))
    job, _prompts, run = _go_with_ams(tmp_path, detector)
    run()
    assert detector.calls["n"] == 2
    assert job.calls[0].confirm is True
    assert job.calls[0].ams_mapping == "1"


def test_upload_only_skips_the_second_ams_read(tmp_path):
    detector = _ams_readings(("PETG", 1), (None, None))
    job, _prompts, run = _go_with_ams(tmp_path, detector, start=False)
    run()
    assert detector.calls["n"] == 1
    assert job.calls[0].confirm is False


def test_preview_labels_never_run_into_their_values(tmp_path):
    """"Temperatures" is longer than the old fixed 11-column label field."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=_sliced_3mf(tmp_path)), job=Recorder())
    prompts = ScriptedPrompts([stl, True, "PLA", "standard", False, "cancel"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    rows = [m for m in prompts.printed if m.startswith(("Model", "Feed", "Temperatures", "Estimate"))]
    assert len(rows) == 4
    assert all(line.split(" ", 1)[0] in ("Model", "Feed", "Temperatures", "Estimate") for line in rows)
    assert len({len(line) - len(line.split(" ", 1)[1].lstrip()) for line in rows}) == 1, "values are not aligned"


# ---------------------------------------------------------------------------
# Orientation flags
# ---------------------------------------------------------------------------


def test_orientation_flags_reach_the_slice(tmp_path):
    from bambu_cli.cliparse import build_parser

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(), slice=slicer, job=Recorder(return_value=sliced))
    prompts = ScriptedPrompts([True, "PLA", "standard", False, "print"])
    args = build_parser().parse_args(["go", stl, "--face", "2", "--rotate", "z=15"])
    cmd_go(args, GoDeps(prompts=prompts, steps=steps))
    slice_ns = slicer.calls[0]
    assert slice_ns.face == 2 and slice_ns.orient is None and slice_ns.rotate == [("z", 15.0)]
    # A person at the wizard sees the pose drawn while it slices.
    assert slice_ns.orient_preview is True


def test_orient_keep_reaches_the_slice(tmp_path):
    from bambu_cli.cliparse import build_parser

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(), slice=slicer, job=Recorder(return_value=sliced))
    prompts = ScriptedPrompts([True, "PLA", "standard", False, "print"])
    cmd_go(build_parser().parse_args(["go", stl, "--orient", "keep"]), GoDeps(prompts=prompts, steps=steps))
    assert slicer.calls[0].orient == "keep"


def test_no_orientation_flags_slice_the_default(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(), slice=slicer, job=Recorder(return_value=sliced))
    prompts = ScriptedPrompts([True, "PLA", "standard", False, "print"])
    cmd_go(_args(source=stl), GoDeps(prompts=prompts, steps=steps))
    assert getattr(slicer.calls[0], "orient", None) is None and getattr(slicer.calls[0], "face", None) is None


def test_face_with_orient_fails_before_any_prompt(tmp_path):
    from bambu_cli.cliparse import build_parser

    _install_ready_settings(tmp_path)
    prompts = ScriptedPrompts([])
    steps = GoSteps(download=Recorder(), slice=Recorder(), job=Recorder())
    args = build_parser().parse_args(["go", _make_stl(tmp_path), "--face", "1", "--orient", "keep"])
    with pytest.raises(BambuError) as caught:
        cmd_go(args, GoDeps(prompts=prompts, steps=steps))
    assert caught.value.failed_step == "validate"
    assert steps.slice.calls == []


# ---------------------------------------------------------------------------
# Preview action menu: edit/re-slice loop, save, cancel, pre-sliced omission
# ---------------------------------------------------------------------------


class TrackingPrompts(ScriptedPrompts):
    """ScriptedPrompts that also records choices and defaults passed to every prompt."""

    def __init__(self, answers):
        super().__init__(answers)
        self.choice_calls = []
        self.confirm_calls = []
        self.text_calls = []

    def text(self, message, *, default=None):
        self.text_calls.append((message, default))
        return super().text(message, default=default)

    def choice(self, message, choices, *, default=None):
        self.choice_calls.append((message, list(choices), default))
        return super().choice(message, choices, default=default)

    def confirm(self, message, *, default=False):
        self.confirm_calls.append((message, default))
        return super().confirm(message, default=default)


def _workdir_slicer(workdirs_seen=None):
    """Fake slicer that writes a valid sliced .3mf inside ns.output (state.workdir)."""
    calls = []

    def fake_slice(ns=None, **kwargs):
        calls.append(ns)
        if workdirs_seen is not None:
            workdirs_seen.append(ns.output)
        out = os.path.join(ns.output, "cube.gcode.3mf")
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><metadata key="prediction" value="600"/><metadata key="weight" value="10"/></config>',
            )
        return out

    fake_slice.calls = calls
    return fake_slice


def test_preview_menu_choices_and_safe_default_for_sliced_file(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    slicer = _workdir_slicer()
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=Recorder())
    prompts = TrackingPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "cancel"])

    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    preview_call = next(c for c in prompts.choice_calls if c[0] == "Next action")
    assert preview_call[1] == ["print", "upload", "edit", "save", "cancel"]
    assert preview_call[2] != "print"
    assert preview_call[2] == "cancel"


def test_presliced_local_file_omits_edit_and_save_at_preview(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder()
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=slicer, job=job)
    prompts = TrackingPrompts([presliced, True, "PLA", "standard", False, "cancel"])

    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    preview_call = next(c for c in prompts.choice_calls if c[0] == "Next action")
    assert preview_call[1] == ["print", "upload", "cancel"]
    assert "edit" not in preview_call[1]
    assert "save" not in preview_call[1]
    assert preview_call[2] == "cancel"
    assert slicer.calls == []
    assert job.calls == []


def test_presliced_in_workdir_omits_edit_but_offers_save(tmp_path):
    _install_ready_settings(tmp_path)
    inner = _sliced_3mf(tmp_path, name="inner.gcode.3mf")
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.write(inner, arcname="inner.gcode.3mf")
    slicer = Recorder()
    steps = GoSteps(download=Recorder(), slice=slicer, job=Recorder())
    prompts = TrackingPrompts([str(bundle), True, "PLA", "standard", False, "cancel"])

    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    preview_call = next(c for c in prompts.choice_calls if c[0] == "Next action")
    assert preview_call[1] == ["print", "upload", "save", "cancel"]
    assert slicer.calls == []


def test_cancel_at_preview_deletes_workdir_and_leaves_no_3mf_in_cwd(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    workdirs = []
    slicer = _workdir_slicer(workdirs)
    job = Recorder()
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=job)

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "cancel"])

    old = os.getcwd()
    os.chdir(cwd)
    try:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    finally:
        os.chdir(old)

    assert len(workdirs) == 1
    assert not os.path.exists(workdirs[0]), "cancel must delete state.workdir"
    assert list(cwd.iterdir()) == [], "cancel must leave no new files in cwd"
    assert job.calls == []


def test_save_at_preview_moves_sliced_3mf_to_cwd_and_cleans_workdir(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    workdirs = []
    slicer = _workdir_slicer(workdirs)
    job = Recorder()
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=job)

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, "save"])

    old = os.getcwd()
    os.chdir(cwd)
    try:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    finally:
        os.chdir(old)

    saved = cwd / "cube.gcode.3mf"
    assert saved.is_file()
    assert any(str(saved) in m for m in prompts.printed)
    assert not os.path.exists(workdirs[0]), "workdir should be cleaned up after moving sliced file"
    assert job.calls == []


def test_edit_settings_reslices_without_redownloading_in_same_workdir(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    workdirs = []
    download = Recorder(return_value=stl)
    slicer = _workdir_slicer(workdirs)
    job = Recorder()
    detector = _ams_readings(("PLA", 0))
    steps = GoSteps(download=download, slice=slicer, job=job, ams_material=detector)

    prompts = TrackingPrompts(
        [
            "https://example.com/cube.stl",  # source
            True,  # printer
            "PLA",  # material (detected in AMS slot 0)
            "standard",  # quality
            False,  # supports
            "edit",  # preview menu -> edit
            "material",  # edit menu -> material
            "PETG",  # new material
            "quality",  # edit menu -> quality
            "fine",  # new quality
            "supports",  # edit menu -> supports
            True,  # new supports
            "orientation",  # edit menu -> orientation
            "face",  # orientation mode -> face
            "not-a-num",  # invalid face -> re-prompt
            "0",  # out-of-range face -> re-prompt
            "3",  # valid face
            "done",  # finish editing -> triggers re-slice
            "print",  # preview menu -> print
        ]
    )
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    # Downloaded only once; sliced twice in the same workdir.
    assert len(download.calls) == 1
    assert len(slicer.calls) == 2
    assert workdirs[0] == workdirs[1]

    # Second slice carries all edited settings.
    reslice = slicer.calls[1]
    assert reslice.file == stl
    assert reslice.filament == "Bambu PETG Basic @base"
    assert reslice.quality == "high"
    assert reslice.supports is True
    assert reslice.face == 3
    assert reslice.orient is None

    # Editing material reused cached AMS detection without re-querying during edit.
    # (1 call at initial material step + 1 call in _ams_change_problem before print; 0 during edit).
    assert detector.calls["n"] == 2
    # Job runs with external spool because PETG != detected PLA.
    assert len(job.calls) == 1
    assert job.calls[0].confirm is True
    assert getattr(job.calls[0], "use_ams", False) is False

    # Edit prompts used current WizardState values as defaults.
    material_calls = [c for c in prompts.choice_calls if c[0] == "Material"]
    assert material_calls[1][2] == "PLA"
    quality_calls = [c for c in prompts.choice_calls if c[0] == "Quality"]
    assert quality_calls[1][2] == "standard"
    supports_calls = [c for c in prompts.confirm_calls if "overhangs" in c[0]]
    assert supports_calls[1][1] is False


def test_edit_orientation_keep_and_auto(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    download = Recorder(return_value=stl)
    slicer = _workdir_slicer()
    steps = GoSteps(download=download, slice=slicer, job=Recorder())

    prompts = TrackingPrompts(
        [
            "https://example.com/cube.stl",
            True,
            "PLA",
            "standard",
            False,
            "edit",
            "orientation",
            "keep",
            "done",  # re-slice with orient=keep
            "edit",
            "orientation",
            "auto",
            "done",  # re-slice with orient=auto
            "edit",
            "orientation",
            "face",
            "4",
            "done",  # re-slice with face=4
            "edit",
            "orientation",
            "face",
            "4",
            "done",  # unchanged face=4 -> no extra re-slice
            "cancel",
        ]
    )
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert len(download.calls) == 1
    assert len(slicer.calls) == 4
    assert slicer.calls[1].orient == "keep" and slicer.calls[1].face is None
    assert slicer.calls[2].orient == "auto" and slicer.calls[2].face is None
    assert slicer.calls[3].face == 4 and slicer.calls[3].orient is None

    orient_calls = [c for c in prompts.choice_calls if c[0] == "Orientation"]
    assert orient_calls[0][2] == "auto"
    assert orient_calls[1][2] == "keep"
    assert orient_calls[2][2] == "auto"
    assert orient_calls[3][2] == "face"
    face_text_calls = [c for c in prompts.text_calls if c[0].startswith("Face number")]
    assert face_text_calls[0][1] == "1"
    assert face_text_calls[1][1] == "4"


def test_edit_then_done_without_changes_does_not_reslice(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    download = Recorder(return_value=stl)
    slicer = _workdir_slicer()
    steps = GoSteps(download=download, slice=slicer, job=Recorder())

    prompts = ScriptedPrompts(
        [
            "https://example.com/cube.stl",
            True,
            "PLA",
            "standard",
            False,
            "edit",
            "done",  # no edits -> must not re-slice
            "edit",
            "quality",
            "standard",  # same value -> must not re-slice
            "done",
            "cancel",
        ]
    )
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert len(download.calls) == 1
    assert len(slicer.calls) == 1


@pytest.mark.parametrize(
    "tail",
    [
        [prompts_mod.CANCELLED],  # Ctrl-C at preview menu
        ["edit", prompts_mod.CANCELLED],  # Ctrl-C at edit menu
        ["edit", "material", prompts_mod.CANCELLED],  # Ctrl-C at edit material
        ["edit", "orientation", "face", prompts_mod.CANCELLED],  # Ctrl-C at face prompt
    ],
)
def test_cancel_signal_at_preview_or_edit_exits_5_and_cleans_workdir(tmp_path, tail, capsys):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    workdirs = []
    slicer = _workdir_slicer(workdirs)
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=Recorder())
    prompts = ScriptedPrompts(["https://example.com/cube.stl", True, "PLA", "standard", False, *tail])

    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert ei.value.exit_code == 5
    assert "cancelled" in capsys.readouterr().err.lower()
    assert len(workdirs) == 1
    assert not os.path.exists(workdirs[0]), "workdir must be cleaned up on Ctrl-C/EOF"


# ---------------------------------------------------------------------------
# Unified filament source selector in `plate go`
# ---------------------------------------------------------------------------


def _sample_trays():
    from bambu_cli.interactive.core import AmsTrayOption

    return [
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=True),
        AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", color="0000FF", remain=60, active=False),
        AmsTrayOption(slot=2, label="A3", material_type="PLA", preset="PLA", color="111111", remain=90, active=False),
        AmsTrayOption(slot=3, label="A4", material_type="PLA-CF", preset=None, color="222222", remain=40, active=False),
    ]


def test_wizard_select_non_active_ams_tray_maps_slot_and_derives_material(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    job = Recorder(return_value=None)
    trays = _sample_trays()
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=job, ams_material=lambda _args: trays)
    # Picks A2 (PETG) — no separate Material prompt needed!
    prompts = ScriptedPrompts([stl, True, "A2", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert any("A2 — PETG, #0000FF, 60%" in line for line in prompts.printed)
    assert any("external — External spool" in line for line in prompts.printed)
    assert any("AMS A2 (PETG)" in line for line in prompts.printed)
    assert "choice:Material" not in prompts.asked
    assert job.calls[0].use_ams is True
    assert job.calls[0].ams_mapping == "1"


def test_wizard_select_same_material_non_active_tray_maps_chosen_slot(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder(return_value=None)
    trays = _sample_trays()
    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=sliced), job=job, ams_material=lambda _args: trays)
    prompts = ScriptedPrompts([stl, True, "A3", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert any("AMS A3 (PLA)" in line for line in prompts.printed)
    assert job.calls[0].use_ams is True
    assert job.calls[0].ams_mapping == "2"


def test_wizard_select_unrecognized_tray_prompts_for_material_preset(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder(return_value=None)
    trays = _sample_trays()
    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=sliced), job=job, ams_material=lambda _args: trays)
    prompts = ScriptedPrompts([stl, True, "A4", "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert "choice:Material" in prompts.asked
    assert any("AMS A4 (PLA-CF)" in line for line in prompts.printed)
    assert job.calls[0].use_ams is True
    assert job.calls[0].ams_mapping == "3"


def test_wizard_select_external_spool_disables_ams_even_with_matching_tray(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder(return_value=None)
    trays = _sample_trays()
    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=sliced), job=job, ams_material=lambda _args: trays)
    # User selects external spool and PLA even though A1 holds PLA.
    prompts = ScriptedPrompts([stl, True, "external", "PLA", "standard", False, "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert any("External spool" in line for line in prompts.printed)
    assert not getattr(job.calls[0], "use_ams", False)
    assert getattr(job.calls[0], "ams_mapping", None) is None


def test_wizard_refuses_print_when_selected_non_active_tray_changes_before_confirm(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder(return_value=None)
    trays_before = _sample_trays()
    trays_after = [t for t in trays_before if t.slot != 1]  # A2 removed
    reads = {"n": 0}

    def changing(_args):
        reads["n"] += 1
        return trays_before if reads["n"] == 1 else trays_after

    steps = GoSteps(download=Recorder(return_value=stl), slice=Recorder(return_value=sliced), job=job, ams_material=changing)
    prompts = ScriptedPrompts([stl, True, "A2", "standard", False, "print"])
    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))
    assert ei.value.exit_code == 4
    assert "PETG in AMS A2 is no longer loaded" in str(ei.value)
    assert job.calls == []


def test_edit_material_clears_mismatched_selected_ams_slot(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    slicer = _workdir_slicer()
    job = Recorder(return_value=None)
    trays = _sample_trays()
    steps = GoSteps(download=Recorder(return_value=stl), slice=slicer, job=job, ams_material=lambda _args: trays)
    # Pick A2 (PETG), then edit material to ABS -> should clear A2 slot and fall back to External spool.
    prompts = ScriptedPrompts([stl, True, "A2", "standard", False, "edit", "material", "ABS", "done", "print"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert len(slicer.calls) == 2
    assert not getattr(job.calls[0], "use_ams", False)
    assert getattr(job.calls[0], "ams_mapping", None) is None


def test_dual_nozzle_go_skips_slicing_prompts_and_uploads_presliced(tmp_path):
    from bambu_cli.interactive.session import WizardState, _preview_menu_choices

    _install_ready_settings(tmp_path, printer_model="H2D", orca_slicer="", profiles_dir="")
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder(return_value=presliced)
    job = Recorder(return_value=None)
    steps = GoSteps(download=Recorder(return_value=presliced), slice=slicer, job=job)
    # Prompts: source, confirm printer, next action ("upload" — no material/quality/supports!)
    prompts = ScriptedPrompts([presliced, True, "upload"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert slicer.calls == []
    assert len(job.calls) == 1
    assert job.calls[0].confirm is False
    assert [label for label in prompts.asked if label.startswith("choice:")] == ["choice:Next action"]
    assert "print" not in _preview_menu_choices(WizardState(), can_start_print=False)
    assert "upload" in _preview_menu_choices(WizardState(), can_start_print=False)
    assert any("Upload-only mode" in line for line in prompts.printed)
    assert any("printer's screen" in line for line in prompts.printed)


def test_dual_nozzle_go_fails_fast_on_local_stl_and_sliceable_url(tmp_path):
    from bambu_cli.constants import EXIT_CONFIG_ERROR

    _install_ready_settings(tmp_path, printer_model="H2DPRO", orca_slicer="", profiles_dir="")
    stl = _make_stl(tmp_path)
    download = Recorder()
    slicer = Recorder()
    steps = GoSteps(download=download, slice=slicer, job=Recorder())

    with pytest.raises(BambuError) as ei:
        cmd_go(_args(), GoDeps(prompts=ScriptedPrompts([stl]), steps=steps))
    assert ei.value.exit_code == EXIT_CONFIG_ERROR
    assert "H2D Pro" in str(ei.value)
    assert slicer.calls == []

    # Known-sliceable URL fails immediately after _step_printer without downloading or slicing prompts.
    with pytest.raises(BambuError) as ei_url:
        cmd_go(_args(), GoDeps(prompts=ScriptedPrompts(["https://example.com/benchy.stl", True]), steps=steps))
    assert ei_url.value.exit_code == EXIT_CONFIG_ERROR
    assert "H2D Pro" in str(ei_url.value)
    assert download.calls == []
    assert slicer.calls == []


def test_multi_printer_switch_to_dual_nozzle_applies_upload_only_flow(tmp_path):
    from bambu_cli import context as context_mod

    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    raw_cfg = {
        "default_printer": "p1s",
        "printers": {
            "p1s": {"printer_ip": "192.0.2.10", "serial": "01S000000000001", "model": "P1S", "nozzle": "0.4"},
            "h2d": {"printer_ip": "192.0.2.11", "serial": "01S000000000002", "model": "H2D", "nozzle": "0.4"},
        },
    }
    context_mod.set_current(
        RuntimeContext(
            settings=Settings(printer_ip="192.0.2.10", printer_model="P1S"),
            raw_config=raw_cfg,
            printer_name="p1s",
        )
    )
    job = Recorder(return_value=None)
    steps = GoSteps(download=Recorder(), slice=Recorder(), job=job)
    # Choose presliced source, switch to "h2d", then pick "upload" directly (no material/quality/supports).
    prompts = ScriptedPrompts([presliced, "h2d", "upload"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    assert len(job.calls) == 1
    assert job.calls[0].confirm is False
    assert context_mod.current_settings().printer_model == "H2D"


def test_wizard_material_step_neutralizes_escape_sequences_in_tray_type_and_color(tmp_path):
    from bambu_cli.interactive.core import AmsTrayOption

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    osc52 = "\x1b]52;c;ZWNobw==\x07"
    csi = "\x1b[2J"
    trays = [
        AmsTrayOption(
            slot=0,
            label="A1",
            material_type=f"PLA{osc52}",
            preset="PLA",
            color=f"FF0000{csi}",
            remain=80,
            active=True,
        )
    ]
    steps = GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(return_value=sliced),
        job=Recorder(return_value=None),
        ams_material=lambda _args: trays,
    )
    prompts = ScriptedPrompts([stl, True, "A1", "standard", False, "cancel"])
    cmd_go(_args(), GoDeps(prompts=prompts, steps=steps))

    tray_lines = [line for line in prompts.printed if "A1 —" in line]
    assert len(tray_lines) == 1
    assert "PLA" in tray_lines[0] and "#FF0000" in tray_lines[0]
    assert all("\x1b" not in line and "\x07" not in line for line in prompts.printed)

