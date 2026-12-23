"""Unit tests for the shared wizard/TUI core (bambu_cli.interactive.core).

These cover the pieces both front-ends depend on directly — source validation,
AMS detection, the prepare pipeline, the preview rows, the job namespace and
workdir hygiene — without a TTY, a pilot, a printer, or a real slicer. The
wizard's own choreography stays covered by tests/test_interactive_session.py.
"""

from __future__ import annotations

import argparse
import os
import zipfile

import pytest

from bambu_cli import context as _context  # noqa: E402
from bambu_cli import utils  # noqa: E402
from bambu_cli.context import RuntimeContext, Settings  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.interactive import core  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)
    utils._LAST_ERROR_PAYLOAD = None
    utils._LAST_DOWNLOAD_PAYLOAD = None


def _install_ready_settings(tmp_path, **overrides):
    from dataclasses import replace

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


def _args(**overrides):
    ns = argparse.Namespace(cmd="tui", json=False, sim=False, verbose=False)
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


class Recorder:
    def __init__(self, return_value=None, raises=None):
        self.calls = []
        self.return_value = return_value
        self.raises = raises

    def __call__(self, ns=None, **kwargs):
        self.calls.append(ns)
        if self.raises is not None:
            raise self.raises
        return self.return_value


# ---------------------------------------------------------------------------
# validate_source
# ---------------------------------------------------------------------------


def test_validate_source_accepts_local_model(tmp_path):
    stl = _make_stl(tmp_path)
    source, error = core.validate_source(f"  {stl}  ")
    assert source == stl
    assert error is None


def test_validate_source_rejects_empty_missing_dir_and_extension(tmp_path):
    assert core.validate_source("")[1] == "Please enter a URL or file path."
    assert "File not found" in core.validate_source(str(tmp_path / "nope.stl"))[1]
    assert "directory" in core.validate_source(str(tmp_path))[1]
    bad = tmp_path / "notes.txt"
    bad.write_text("x", encoding="utf-8")
    assert "Unsupported file type" in core.validate_source(str(bad))[1]


def test_validate_source_rejects_leading_dash(tmp_path):
    source, error = core.validate_source("-foo.stl")
    assert source is None
    assert error is not None and error.startswith("Source cannot start with '-'")


def test_validate_source_accepts_http_url():
    source, error = core.validate_source("https://example.com/cube.stl")
    assert error is None
    assert source == "https://example.com/cube.stl"


# ---------------------------------------------------------------------------
# AMS detection
# ---------------------------------------------------------------------------


def test_match_material_preset_maps_known_and_unknown():
    assert core.match_material_preset("pla") == "PLA"
    assert core.match_material_preset(" abs ") == "ABS"
    assert core.match_material_preset("PLA-CF") is None
    assert core.match_material_preset(None) is None


def test_detect_ams_material_records_slot_from_callback():
    def detector(args, on_active_slot=None):
        on_active_slot(3)
        return "PETG"

    material, slot = core.detect_ams_material(detector, _args())
    assert (material, slot) == ("PETG", 3)


def test_detect_ams_material_supports_single_arg_test_seams():
    material, slot = core.detect_ams_material(lambda args: "PLA", _args())
    assert (material, slot) == ("PLA", None)


def test_detect_ams_material_drops_unknown_material_and_its_slot():
    def detector(args, on_active_slot=None):
        on_active_slot(2)
        return "PLA-CF"

    assert core.detect_ams_material(detector, _args()) == (None, None)


def test_read_loaded_ams_material_swallows_errors(tmp_path, monkeypatch):
    _install_ready_settings(tmp_path)

    class BoomPrinter:
        def status(self):
            raise RuntimeError("mqtt down")

    monkeypatch.setattr("bambu_cli.context.RuntimeContext.printer", lambda self: BoomPrinter())
    assert core.read_loaded_ams_material(_args()) is None


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def test_preflight_problem_none_when_ready(tmp_path):
    _install_ready_settings(tmp_path)
    assert core.preflight_problem(_args()) is None


def test_preflight_problem_reports_unconfigured_printer(tmp_path):
    _install_ready_settings(tmp_path, printer_ip="0.0.0.0")
    problem = core.preflight_problem(_args())
    assert problem is not None and "plate setup" in problem
    # --sim gets past the unconfigured-IP gate (the slicer checks still apply).
    assert core.preflight_problem(_args(sim=True)) is None


def test_preflight_problem_reports_missing_profiles(tmp_path):
    settings = _install_ready_settings(tmp_path)
    import shutil

    shutil.rmtree(os.path.join(settings.profiles_dir, "process"))
    # Default preflight_problem checks only printer config so pre-sliced files can proceed.
    assert core.preflight_problem(_args()) is None
    # Slicer readiness is checked separately (or with require_slicer=True).
    problem = core.preflight_problem(_args(), require_slicer=True)
    assert problem is not None
    assert "profiles" in problem.lower()
    assert core.slicer_preflight_problem(settings) == problem


def test_slice_fetched_model_missing_slicer_allows_presliced_and_blocks_stl(tmp_path):
    _install_ready_settings(tmp_path, orca_slicer="/no/such/orca")
    workdir = str(tmp_path / "work")
    os.makedirs(workdir)

    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder()
    state = core.WizardState(source=presliced)
    result = core.slice_fetched_model(core.GoSteps(slice=slicer), state, workdir, presliced)
    assert result == presliced
    assert state.printable_path == presliced
    assert state.sliced is False
    assert slicer.calls == []

    stl = _make_stl(tmp_path)
    stl_state = core.WizardState(source=stl)
    with pytest.raises(BambuError) as ei:
        core.slice_fetched_model(core.GoSteps(slice=slicer), stl_state, workdir, stl)
    assert ei.value.exit_code == 1
    assert "OrcaSlicer" in str(ei.value)
    assert slicer.calls == []


# ---------------------------------------------------------------------------
# run_prepare_pipeline
# ---------------------------------------------------------------------------


def test_run_prepare_pipeline_downloads_then_slices(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    download = Recorder(return_value=stl)
    slicer = Recorder(return_value=sliced)
    steps = core.GoSteps(download=download, slice=slicer)

    state = core.WizardState(source="https://example.com/cube.stl", material="PETG", quality="fine")
    workdir = str(tmp_path / "work")
    os.makedirs(workdir)
    model_path = core.run_prepare_pipeline(steps, state, workdir)

    assert model_path == stl
    assert download.calls[0].url == "https://example.com/cube.stl"
    assert download.calls[0].output == workdir
    # the "fine" preset maps onto OrcaSlicer's "high" quality profile
    assert slicer.calls[0].quality == "high"
    assert state.printable_path == sliced
    assert state.sliced is True


def test_run_prepare_pipeline_local_presliced_skips_slicer(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder()
    steps = core.GoSteps(download=Recorder(), slice=slicer)

    state = core.WizardState(source=presliced)
    model_path = core.run_prepare_pipeline(steps, state, str(tmp_path))

    assert model_path == presliced
    assert slicer.calls == []
    assert state.sliced is False
    assert state.printable_path == presliced


def test_run_prepare_pipeline_extracts_local_zip_then_slices(tmp_path):
    _install_ready_settings(tmp_path)
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("model.stl", "solid cube\nendsolid cube\n")
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = core.GoSteps(download=Recorder(), slice=slicer)

    workdir = str(tmp_path / "work")
    os.makedirs(workdir)
    state = core.WizardState(source=str(bundle))
    model_path = core.run_prepare_pipeline(steps, state, workdir)

    assert model_path.endswith("model.stl")
    assert state.sliced is True
    assert len(slicer.calls) == 1


def test_run_prepare_pipeline_aborts_when_download_returns_nothing(tmp_path):
    _install_ready_settings(tmp_path)
    steps = core.GoSteps(download=Recorder(return_value=None), slice=Recorder())
    state = core.WizardState(source="https://example.com/cube.stl")
    with pytest.raises(BambuError) as ei:
        core.run_prepare_pipeline(steps, state, str(tmp_path))
    assert ei.value.exit_code == 3


def test_run_prepare_pipeline_annotates_slicer_failure_with_next_command(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = core.GoSteps(
        download=Recorder(return_value=stl),
        slice=Recorder(raises=BambuError("slicer exploded", exit_code=4)),
    )
    state = core.WizardState(source="https://example.com/cube.stl")
    with pytest.raises(BambuError) as ei:
        core.run_prepare_pipeline(steps, state, str(tmp_path))
    assert ei.value.next_command == ["slice", stl, "-v"]


# ---------------------------------------------------------------------------
# preview_rows
# ---------------------------------------------------------------------------


def test_preview_rows_for_sliced_model(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    state = core.WizardState(material="PETG", quality="fine", supports=True, printable_path=sliced, sliced=True)
    rows = dict(core.preview_rows(state, str(tmp_path / "cube.stl")))
    assert rows["Model"] == "cube.stl"
    assert "0.4mm nozzle" in rows["Printer"]
    assert rows["Material"].startswith("PETG")
    assert "0.12mm" in rows["Material"]
    assert "Supports: yes" in rows["Material"]
    assert "1h" in rows["Estimate"] or "min" in rows["Estimate"]


def test_preview_rows_presliced_flags_material_not_applied(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    state = core.WizardState(material="PETG", printable_path=presliced, sliced=False)
    rows = dict(core.preview_rows(state, presliced))
    assert rows["Material"] == core.PRESLICED_MATERIAL_LINE
    assert "PETG" not in rows["Material"]


def test_preview_rows_gcode_has_no_estimate(tmp_path):
    _install_ready_settings(tmp_path)
    gcode = tmp_path / "part.gcode"
    gcode.write_text("G28\n", encoding="utf-8")
    state = core.WizardState(printable_path=str(gcode), sliced=False)
    rows = dict(core.preview_rows(state, str(gcode)))
    assert rows["Estimate"] == "estimate unavailable (pre-sliced file)"


def test_preview_rows_unreadable_estimate(tmp_path):
    _install_ready_settings(tmp_path)
    empty = tmp_path / "empty.gcode.3mf"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("noise.txt", "nothing useful")
    state = core.WizardState(printable_path=str(empty), sliced=True)
    rows = dict(core.preview_rows(state, str(empty)))
    assert "Couldn't read a time estimate" in rows["Estimate"]


# ---------------------------------------------------------------------------
# build_job_namespace — the only place confirm=True can be set
# ---------------------------------------------------------------------------


def test_build_job_namespace_carries_confirm_and_flags(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    state = core.WizardState(printable_path=sliced)
    ns = core.build_job_namespace(state, _args(sim=True, verbose=True), confirm=True)
    assert ns.source == sliced
    assert ns.confirm is True
    assert ns.sim is True
    assert ns.verbose is True


def test_build_job_namespace_sets_ams_only_when_detected_material_kept(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    kept = core.WizardState(printable_path=sliced, material="PLA", detected_ams_material="PLA", detected_ams_slot=2)
    ns = core.build_job_namespace(kept, _args(), confirm=False)
    assert ns.use_ams is True
    assert ns.ams_mapping == "2"

    # Different material chosen -> conservative external-spool default.
    changed = core.WizardState(printable_path=sliced, material="PETG", detected_ams_material="PLA", detected_ams_slot=2)
    ns = core.build_job_namespace(changed, _args(), confirm=False)
    assert not getattr(ns, "use_ams", False)

    # Detected material but no firm active slot -> no AMS feed either.
    slotless = core.WizardState(printable_path=sliced, material="PLA", detected_ams_material="PLA")
    ns = core.build_job_namespace(slotless, _args(), confirm=False)
    assert not getattr(ns, "use_ams", False)


# ---------------------------------------------------------------------------
# workdir hygiene
# ---------------------------------------------------------------------------


def test_under_workdir():
    assert core.under_workdir(os.path.join("/tmp", "wd", "a.stl"), os.path.join("/tmp", "wd"))
    assert core.under_workdir(os.path.join("/tmp", "wd"), os.path.join("/tmp", "wd"))
    assert not core.under_workdir(os.path.join("/tmp", "other", "a.stl"), os.path.join("/tmp", "wd"))
    assert not core.under_workdir("/tmp/a.stl", None)


def test_make_workdir_and_cleanup_workdir(tmp_path):
    workdir = core.make_workdir(prefix="bambu-core-test-")
    assert os.path.isdir(workdir)
    state = core.WizardState(workdir=workdir)
    core.cleanup_workdir(state)
    assert not os.path.exists(workdir)
    # Idempotent: a second cleanup is a no-op, not an error.
    core.cleanup_workdir(state)


def test_cleanup_workdir_keeps_a_preserved_file(tmp_path, monkeypatch):
    workdir = core.make_workdir(prefix="bambu-core-test-")
    kept = os.path.join(workdir, "keep.3mf")
    with open(kept, "w", encoding="utf-8") as fh:
        fh.write("x")
    state = core.WizardState(workdir=workdir, kept_path=kept)
    core.cleanup_workdir(state)
    assert os.path.exists(kept)
    core.cleanup_workdir(core.WizardState(workdir=workdir))
    assert not os.path.exists(workdir)


def test_cleanup_workdir_honors_keep_env(monkeypatch):
    workdir = core.make_workdir(prefix="bambu-core-test-")
    monkeypatch.setenv("BAMBU_KEEP_WORKDIR", "1")
    core.cleanup_workdir(core.WizardState(workdir=workdir))
    assert os.path.isdir(workdir)
    monkeypatch.delenv("BAMBU_KEEP_WORKDIR")
    core.cleanup_workdir(core.WizardState(workdir=workdir))


def test_preserve_printable_leaves_user_file_in_place(tmp_path):
    presliced = _sliced_3mf(tmp_path, name="mine.gcode.3mf")
    workdir = str(tmp_path / "work")
    os.makedirs(workdir)
    state = core.WizardState(printable_path=presliced, workdir=workdir)
    assert core.preserve_printable(state) == presliced
    assert os.path.exists(presliced)


def test_preserve_printable_moves_workdir_file_into_cwd(tmp_path):
    workdir = str(tmp_path / "work")
    os.makedirs(workdir)
    printable = _sliced_3mf(tmp_path / "work", name="cube.gcode.3mf")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    state = core.WizardState(printable_path=printable, workdir=workdir)
    old = os.getcwd()
    os.chdir(cwd)
    try:
        kept = core.preserve_printable(state)
    finally:
        os.chdir(old)
    assert kept is not None
    assert os.path.dirname(os.path.abspath(kept)) == str(cwd)
    assert not os.path.exists(printable)


def test_preserve_printable_returns_none_without_a_file(tmp_path):
    assert core.preserve_printable(core.WizardState()) is None
    assert core.preserve_printable(core.WizardState(printable_path=str(tmp_path / "gone.3mf"))) is None


# ---------------------------------------------------------------------------
# GoSteps defaults resolve to the real commands
# ---------------------------------------------------------------------------


def test_gosteps_defaults_resolve_to_real_collaborators():
    from bambu_cli import commands

    steps = core.GoSteps()
    assert steps.get_download() is commands.cmd_download
    assert steps.get_slice() is commands.cmd_slice
    assert steps.get_job() is commands.cmd_job
    assert steps.get_setup() is commands.cmd_setup
    assert steps.get_ams_material() is core.read_loaded_ams_material


def test_gosteps_injection_wins():
    sentinel = object()
    steps = core.GoSteps(download=sentinel, slice=sentinel, job=sentinel, setup=sentinel, ams_material=sentinel)
    assert steps.get_download() is sentinel
    assert steps.get_ams_material() is sentinel


# ---------------------------------------------------------------------------
# SliceOverrides — the wizard must be untouched by their existence
# ---------------------------------------------------------------------------


def test_wizard_state_starts_with_no_overrides():
    assert core.WizardState().overrides.is_empty()


def test_run_prepare_pipeline_passes_the_untouched_namespace_when_no_overrides(tmp_path):
    """`plate go` byte-identity: the slice namespace is what it always was."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    seen = {}

    def capture(ns=None, **kwargs):
        seen["vars"] = dict(vars(ns))
        return sliced

    steps = core.GoSteps(download=Recorder(return_value=stl), slice=capture)
    state = core.WizardState(source="https://example.com/cube.stl", material="PLA", quality="standard")
    core.run_prepare_pipeline(steps, state, str(tmp_path))

    from bambu_cli.interactive.presets import preset_to_job_args
    from bambu_cli.job.predict import _slice_args_for_job

    expected = _slice_args_for_job(stl, preset_to_job_args("PLA", "standard", False, state.source), str(tmp_path))
    assert seen["vars"] == vars(expected)


def test_run_prepare_pipeline_applies_overrides_when_present(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = core.GoSteps(download=Recorder(return_value=stl), slice=slicer)
    state = core.WizardState(source="https://example.com/cube.stl")
    state.overrides = core.SliceOverrides(fields={"walls": 5}, filament={"filament_flow_ratio": "0.9"})
    core.run_prepare_pipeline(steps, state, str(tmp_path))
    assert slicer.calls[0].walls == 5
    assert slicer.calls[0].set_filament == ["filament_flow_ratio=0.9"]


def test_preview_rows_gain_an_overrides_line_only_when_set(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    plain = core.WizardState(printable_path=sliced, sliced=True)
    labels = [label for label, _ in core.preview_rows(plain, sliced)]
    assert labels == ["Model", "Printer", "Material", "Feed", "Temperatures", "Estimate"]

    tuned = core.WizardState(printable_path=sliced, sliced=True)
    tuned.overrides = core.SliceOverrides(fields={"walls": 5})
    rows = dict(core.preview_rows(tuned, sliced))
    assert rows["Overrides"] == "1 set (walls)"

    # A pre-sliced file was never sliced by us, so overrides are not claimed.
    presliced = core.WizardState(printable_path=sliced, sliced=False)
    presliced.overrides = core.SliceOverrides(fields={"walls": 5})
    assert "Overrides" not in dict(core.preview_rows(presliced, sliced))


# ---------------------------------------------------------------------------
# Feed and Temperatures rows; the AMS re-read before printing (2026-11-05 audit, S-2)
# ---------------------------------------------------------------------------


def _with_plate_gcode(path, gcode):
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode)
    return path


def test_feed_row_names_the_ams_slot_only_when_it_feeds(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    fed = core.WizardState(
        material="PETG", detected_ams_material="PETG", detected_ams_slot=6, printable_path=sliced, sliced=True
    )
    assert dict(core.preview_rows(fed, sliced))["Feed"] == "AMS B3 (PETG)"
    changed = core.WizardState(
        material="ABS", detected_ams_material="PETG", detected_ams_slot=6, printable_path=sliced, sliced=True
    )
    assert dict(core.preview_rows(changed, sliced))["Feed"] == "External spool"
    no_slot = core.WizardState(material="PETG", detected_ams_material="PETG", printable_path=sliced, sliced=True)
    assert dict(core.preview_rows(no_slot, sliced))["Feed"] == "External spool"


def test_temperatures_row_shows_the_hottest_targets_in_the_gcode(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _with_plate_gcode(
        _sliced_3mf(tmp_path),
        "M140 S55 ; bed\nM104 S215\nM190 S60\nM109 S220 ; wait\nM104 S0\n; M104 S999 in a comment\n",
    )
    state = core.WizardState(printable_path=sliced, sliced=True)
    assert dict(core.preview_rows(state, sliced))["Temperatures"] == "nozzle up to 220 °C  ·  bed up to 60 °C"


def test_temperatures_row_for_a_plain_gcode_file_and_for_none(tmp_path):
    _install_ready_settings(tmp_path)
    gcode = tmp_path / "part.gcode"
    gcode.write_text("G28\nM104 T1 S230\n", encoding="utf-8")
    state = core.WizardState(printable_path=str(gcode), sliced=False)
    assert dict(core.preview_rows(state, str(gcode)))["Temperatures"] == "nozzle up to 230 °C"
    sliced = _sliced_3mf(tmp_path)
    state = core.WizardState(printable_path=sliced, sliced=True)
    assert dict(core.preview_rows(state, sliced))["Temperatures"] == "not set in the G-code"


def _reader(material, slot):
    def detector(args, on_active_slot=None):
        if slot is not None:
            on_active_slot(slot)
        return material

    return detector


def _fed_state():
    return core.WizardState(material="PETG", detected_ams_material="PETG", detected_ams_slot=2)


def test_ams_change_problem_is_none_when_nothing_changed():
    assert core.ams_change_problem(_reader("PETG", 2), argparse.Namespace(), _fed_state()) is None


def test_ams_change_problem_reads_once_for_developer_mode_when_not_feeding_from_the_ams():
    reads = []

    def detector(*_a):
        reads.append(1)
        return "PLA"

    state = core.WizardState(material="ABS", detected_ams_material="PETG", detected_ams_slot=2)
    assert core.ams_change_problem(detector, argparse.Namespace(), state) is None
    assert reads == [1]


@pytest.mark.parametrize(
    ("material", "slot", "expected"),
    [
        ("PLA", 2, "it had PETG in AMS A3, now PLA in AMS A3"),
        ("PETG", 3, "now PETG in AMS A4"),
        (None, None, "Could not confirm that PETG in AMS A3"),
    ],
)
def test_ams_change_problem_names_what_changed(material, slot, expected):
    problem = core.ams_change_problem(_reader(material, slot), argparse.Namespace(), _fed_state())
    assert problem is not None and expected in problem
    assert "not started" in problem


# ---------------------------------------------------------------------------
# Unified filament source selector (classic AMS inventory + explicit feed)
# ---------------------------------------------------------------------------


def test_parse_loaded_ams_trays_filters_empty_ht_and_out_of_range():
    payload = {
        "ams": {
            "tray_now": "0",
            "ams": [
                {
                    "id": "1",
                    "tray": [
                        {"id": "0", "tray_type": "ABS", "tray_color": "112233FF", "remain": 50},
                    ],
                },
                {
                    "id": "0",
                    "tray": [
                        {"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 80},
                        {"id": "1", "tray_type": "PETG", "tray_color": "0000FFFF", "remain": -1},
                        {"id": "2", "tray_type": "", "tray_color": "00000000", "remain": 0},
                        {"id": "3", "tray_type": "PLA-CF", "tray_color": "101010FF", "remain": 120},
                    ],
                },
                {
                    "id": "128",  # AMS HT unit must be excluded
                    "tray": [{"id": "0", "tray_type": "PA-CF", "tray_color": "222222FF", "remain": 90}],
                },
                {
                    "id": "4",  # slot 16 > MAX_AMS_SLOT_INDEX (15) must be excluded
                    "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 70}],
                },
            ],
        }
    }
    trays = core.parse_loaded_ams_trays(payload)
    assert [(t.slot, t.label, t.material_type, t.preset, t.color, t.remain, t.active) for t in trays] == [
        (0, "A1", "PLA", "PLA", "F2F2F2", 80, True),
        (1, "A2", "PETG", "PETG", "0000FF", None, False),
        (3, "A4", "PLA-CF", None, "101010", 100, False),
        (4, "B1", "ABS", "ABS", "112233", 50, False),
    ]


def test_read_loaded_ams_trays_swallows_errors(tmp_path, monkeypatch):
    _install_ready_settings(tmp_path)

    class BoomPrinter:
        def status(self):
            raise RuntimeError("mqtt down")

    monkeypatch.setattr("bambu_cli.context.RuntimeContext.printer", lambda self: BoomPrinter())
    assert core.read_loaded_ams_trays(_args()) == []


def test_explicit_feed_selection_honors_tray_external_and_bounds(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)

    # Same-material non-active tray A3 (slot 2) overrides active A1 (slot 0).
    same_mat = core.WizardState(
        printable_path=sliced,
        sliced=True,
        material="PLA",
        detected_ams_material="PLA",
        detected_ams_slot=0,
        selected_ams_slot=2,
        selected_ams_material="PLA",
    )
    assert core.ams_feed_slot(same_mat) == 2
    assert core.feed_line(same_mat) == "AMS A3 (PLA)"
    ns = core.build_job_namespace(same_mat, _args(), confirm=True)
    assert ns.use_ams is True
    assert ns.ams_mapping == "2"

    # Explicit External spool overrides matching detected AMS tray.
    ext = core.WizardState(
        printable_path=sliced,
        sliced=True,
        material="PLA",
        detected_ams_material="PLA",
        detected_ams_slot=0,
        selected_external_spool=True,
    )
    assert core.ams_feed_slot(ext) is None
    assert core.feed_line(ext) == "External spool"
    ext_ns = core.build_job_namespace(ext, _args(), confirm=True)
    assert not getattr(ext_ns, "use_ams", False)
    assert getattr(ext_ns, "ams_mapping", None) is None

    # Out-of-range classic slot (>15 / AMS HT) is never mapped.
    ht = core.WizardState(
        printable_path=sliced,
        sliced=True,
        material="PLA",
        selected_ams_slot=128,
        selected_ams_material="PLA",
    )
    assert core.ams_feed_slot(ht) is None


def test_state_matches_prepare_inputs_checks_selected_ams_slot():
    state = core.WizardState(
        source="cube.stl",
        material="PLA",
        quality="standard",
        supports=False,
        sliced=True,
        selected_ams_slot=2,
        selected_ams_material="PLA",
    )
    assert (
        core.state_matches_prepare_inputs(
            state,
            source="cube.stl",
            material="PLA",
            quality="standard",
            supports=False,
            selected_ams_slot=2,
        )
        is True
    )
    assert (
        core.state_matches_prepare_inputs(
            state,
            source="cube.stl",
            material="PLA",
            quality="standard",
            supports=False,
            selected_ams_slot=0,
        )
        is False
    )


def test_ams_change_problem_verifies_specific_non_active_slot():
    trays = [
        core.AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=True),
        core.AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", color="0000FF", remain=60, active=False),
    ]
    state = core.WizardState(
        material="PETG",
        detected_ams_material="PLA",
        detected_ams_slot=0,
        selected_ams_slot=1,
        selected_ams_material="PETG",
    )
    # Non-active slot 1 still holds PETG -> allowed even though A1 is active.
    assert core.ams_change_problem(lambda _args: trays, argparse.Namespace(), state) is None

    # Slot 1 was emptied -> refused.
    emptied = [trays[0]]
    problem = core.ams_change_problem(lambda _args: emptied, argparse.Namespace(), state)
    assert problem is not None and "PETG in AMS A2 is no longer loaded" in problem

    # Slot 1 was swapped to PLA -> refused.
    swapped = [
        trays[0],
        core.AmsTrayOption(slot=1, label="A2", material_type="PLA", preset="PLA", color="00FF00", remain=50, active=False),
    ]
    problem = core.ams_change_problem(lambda _args: swapped, argparse.Namespace(), state)
    assert problem is not None and "it had PETG in AMS A2, now PLA in AMS A2" in problem


def test_match_ams_tray_for_material_precedence_and_fallbacks():
    trays = [
        core.AmsTrayOption(slot=2, label="A3", material_type="PLA", preset="PLA", active=False),
        core.AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", active=False),
        core.AmsTrayOption(slot=3, label="A4", material_type="PLA", preset="PLA", active=True),
        core.AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", active=False),
        core.AmsTrayOption(slot=4, label="B1", material_type="PETG", preset="PETG", active=False),
        core.AmsTrayOption(slot=5, label="B2", material_type="PLA-CF", preset=None, active=False),
    ]
    # 1. Active matching tray wins over preferred_slot and earlier slot order.
    assert core.match_ams_tray_for_material(trays, "PLA", preferred_slot=0) == trays[2]
    # 2. When no matching tray is active, preferred_slot wins over earlier slot order.
    assert core.match_ams_tray_for_material(trays, "PETG", preferred_slot=4) == trays[4]
    # 3. Without active or matching preferred_slot, first matching tray in ascending slot order wins.
    assert core.match_ams_tray_for_material(trays, "petg") == trays[3]
    # 4. Unmatched material / empty trays / None material return None.
    assert core.match_ams_tray_for_material(trays, "ABS") is None
    assert core.match_ams_tray_for_material(trays, None) is None
    assert core.match_ams_tray_for_material([], "PLA") is None


def test_slicer_preflight_problem_checks_dual_nozzle_capability_before_orca_paths():
    settings = Settings(printer_model="H2D", orca_slicer="/no/such/orca", profiles_dir="/no/such/profiles")
    caps = core.active_printer_capabilities(settings)
    assert caps.can_slice is False
    assert caps.can_start_print is False
    assert caps.can_upload is True
    assert core.slicer_preflight_problem(settings) == caps.slice_refusal


@pytest.mark.parametrize("blank_profiles", ["", "   "])
def test_slicer_preflight_problem_reports_unconfigured_profiles_dir(tmp_path, monkeypatch, blank_profiles):
    settings = _install_ready_settings(tmp_path, profiles_dir=blank_profiles)
    monkeypatch.setattr("bambu_cli.config.detect_profiles_dir", lambda: None)

    problem = core.slicer_preflight_problem(settings)
    assert problem is not None
    assert problem.startswith("OrcaSlicer profile directory is not configured.")
    assert "not found under" not in problem

    monkeypatch.setattr("bambu_cli.config.detect_profiles_dir", lambda: "/detected/BBL")
    hint_problem = core.slicer_preflight_problem(settings)
    assert hint_problem is not None
    assert "/detected/BBL" in hint_problem
    assert "profiles_dir" in hint_problem


def test_source_requires_slicing_classifies_local_and_url_sources(tmp_path):
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    gcode = tmp_path / "ready.gcode"
    gcode.write_text("G28\n", encoding="utf-8")
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    assert core.source_requires_slicing(str(stl)) is True
    assert core.source_requires_slicing(str(gcode)) is False
    assert core.source_requires_slicing(str(archive)) is False
    assert core.source_requires_slicing("https://example.com/benchy.stl") is True
    assert core.source_requires_slicing("https://example.com/benchy.gcode.3mf") is False
    assert core.source_requires_slicing("https://www.printables.com/model/3161-3d-benchy") is False


def test_ams_readers_and_detectors_forward_retries_zero(tmp_path, monkeypatch):
    _install_ready_settings(tmp_path)
    recorded_retries: list[int] = []

    class RecordingPrinter:
        def status(self, timeout=None, retries=2, *, require_complete=True):
            recorded_retries.append(retries)
            return {
                "gcode_state": "IDLE",
                "mc_percent": 0,
                "ams": {
                    "tray_now": "0",
                    "ams": [
                        {
                            "id": "0",
                            "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 80}],
                        }
                    ],
                },
            }

    monkeypatch.setattr("bambu_cli.context.RuntimeContext.printer", lambda self: RecordingPrinter())

    assert core.read_loaded_ams_material(_args()) == "PLA"
    assert core.read_loaded_ams_material(_args(), retries=0) == "PLA"
    assert len(core.read_loaded_ams_trays(_args(), retries=0)) == 1
    inv = core.detect_ams_inventory(core.read_loaded_ams_material, _args(), retries=0)
    assert inv.detected_material == "PLA"
    state = core.WizardState(
        material="PLA",
        detected_ams_material="PLA",
        detected_ams_slot=0,
        selected_ams_slot=0,
        selected_ams_material="PLA",
    )
    assert core.ams_change_problem(core.read_loaded_ams_material, _args(), state, retries=0) is None
    assert recorded_retries == [2, 0, 0, 0, 0]


def test_feed_line_and_ams_change_problem_neutralize_escape_sequences(monkeypatch):
    osc52 = "\x1b]52;c;ZWNobw==\x07"
    csi = "\x1b[2J"

    state = core.WizardState(
        material="PLA",
        selected_ams_slot=0,
        selected_ams_material=f"PLA{osc52}",
    )
    line = core.feed_line(state)
    assert "AMS A1" in line
    assert "\x1b" not in line and "\x07" not in line

    # Tray-list detector path: both expected and current tray_type are sanitized.
    trays = [
        core.AmsTrayOption(
            slot=0,
            label="A1",
            material_type=f"PETG{csi}",
            preset="PETG",
            color="0000FF",
            remain=50,
            active=True,
        )
    ]
    tray_problem = core.ams_change_problem(lambda _args: trays, argparse.Namespace(), state)
    assert tray_problem is not None
    assert "PETG" in tray_problem
    assert "\x1b" not in tray_problem and "\x07" not in tray_problem

    # Legacy single-material detector path: expected and current material are sanitized.
    legacy_problem = core.ams_change_problem(_reader("PETG", 0), argparse.Namespace(), state)
    assert legacy_problem is not None
    assert "PETG" in legacy_problem
    assert "\x1b" not in legacy_problem and "\x07" not in legacy_problem

    probe = core._DetectionProbe()
    probe(0)
    monkeypatch.setattr(core, "_run_detector", lambda *_a, **_kw: (f"PETG{csi}", probe))
    direct_problem = core.ams_change_problem(lambda _args: None, argparse.Namespace(), state)
    assert direct_problem is not None
    assert "PETG" in direct_problem
    assert "\x1b" not in direct_problem and "\x07" not in direct_problem
