"""Tests for the TUI orientation feature: pose editor, model view, services and pilot flows."""

from __future__ import annotations

import argparse
import os
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("textual")

from rich.text import Text  # noqa: E402
from textual.widgets import Button, Input, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.mesh import MeshError, OrientRequest  # noqa: E402
from bambu_cli.mesh.formats import write_stl  # noqa: E402
from bambu_cli.mesh.geometry import rotation_about  # noqa: E402
from bambu_cli.mesh.render import Image  # noqa: E402
from bambu_cli.tui import orient_model as om  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.orient import CANCELLED, OrientScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from bambu_cli.tui.services import (  # noqa: E402
    PipelineService,
    StatusSnapshot,
    carry_fetched_model,
    needs_fetch,
)
from bambu_cli.tui.widgets.model_view import draw_model, half_blocks  # noqa: E402
from tests.mesh_shapes import box, thin_plate, write_3mf  # noqa: E402
from tests.tui_text import widget_text  # noqa: E402

_IDLE = StatusSnapshot(ok=True, raw={"gcode_state": "IDLE", "mc_percent": 0}, ams={"units": []})


class FakeStatusProvider:
    def fetch(self, args):
        return _IDLE


class Recorder:
    def __init__(self, return_value=None, raises=None, side_effect=None):
        self.calls = []
        self.return_value = return_value
        self.raises = raises
        self.side_effect = side_effect

    def __call__(self, ns=None, **kwargs):
        self.calls.append(ns)
        if self.raises is not None:
            raise self.raises
        if self.side_effect is not None:
            return self.side_effect(ns)
        return self.return_value


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)


def _install_ready_settings(tmp_path):
    from dataclasses import replace

    from bambu_cli.context import RuntimeContext, Settings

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
    _context.set_current(RuntimeContext(settings=replace(settings)))


def _args(**kwargs):
    base = {"cmd": "tui", "sim": False, "json": False, "verbose": False}
    base.update(kwargs)
    return argparse.Namespace(**base)


def _deps(steps=None, pipeline=None):
    return TuiDeps(
        status_provider=FakeStatusProvider(),
        steps=steps if steps is not None else GoSteps(),
        ams_detector=lambda args: None,
        pipeline=pipeline,
    )


async def _settle(pilot):
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


async def _open_prepare(pilot):
    await pilot.press("ctrl+n")
    await _settle(pilot)
    screen = pilot.app.screen
    assert isinstance(screen, PrepareScreen)
    return screen


def _text(widget) -> str:
    return widget_text(widget)


def _stl(tmp_path, mesh=None, name="part.stl"):
    p = tmp_path / name
    write_stl(str(p), mesh if mesh is not None else thin_plate())
    return str(p)


def _sliced_3mf(tmp_path, name="out.gcode.3mf"):
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "G1 X1\n")
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config><metadata key="prediction" value="2520"/></config>',
        )
    return str(p)


def _slicer(tmp_path, summary=None):
    from bambu_cli.slicer import SliceResult

    sliced = _sliced_3mf(tmp_path)

    def run(_ns):
        if summary is not None:
            return SliceResult(sliced, orientation=summary)
        return sliced

    return Recorder(side_effect=run)


def _downloader(tmp_path_unused=None):
    def run(ns):
        path = os.path.join(ns.output, "dl.stl")
        write_stl(path, thin_plate())
        return path

    return Recorder(side_effect=run)


async def _set_source(screen, value):
    box_ = screen.query_one("#source-input", Input)
    box_.value = value


# --- orient_model ------------------------------------------------------------


def test_with_turn_merges_same_axis():
    r = om.with_turn(om.with_turn(OrientRequest(), "z", 15), "z", 15)
    assert r.rotations == (("z", 30.0),)


def test_with_turn_different_axis_appends():
    r = om.with_turn(om.with_turn(OrientRequest(), "z", 15), "x", 90)
    assert r.rotations == (("z", 15.0), ("x", 90.0))


def test_with_turn_folds_into_half_open_range():
    r = om.with_turn(om.with_turn(OrientRequest(), "x", 90), "x", 90)
    assert r.rotations == (("x", 180.0),)
    r = om.with_turn(r, "x", 90)
    assert r.rotations == (("x", -90.0),)
    r = om.with_turn(OrientRequest(), "y", -180)
    assert r.rotations == (("y", 180.0),)


def test_with_turn_dropping_zero_sum():
    r = om.with_turn(om.with_turn(OrientRequest(), "z", 90), "z", -90)
    assert r.rotations == ()
    r = om.with_turn(om.with_turn(OrientRequest(), "z", 180), "z", 180)
    assert r.rotations == ()


_KEEP = OrientRequest(mode="keep")


def test_flags_variants():
    # Relative to the default (auto): it needs no flag, keeping the file's pose does.
    assert OrientRequest(mode="auto") == om.DEFAULT_REQUEST
    assert om.flags(om.DEFAULT_REQUEST) == ""
    assert om.flags(_KEEP) == "--orient keep"
    assert om.flags(OrientRequest(face=2)) == "--face 2"
    r = om.with_turn(om.with_turn(OrientRequest(face=2), "z", 15), "x", 90)
    assert om.flags(r) == "--face 2 --rotate z=15 --rotate x=90"
    assert om.flags(om.with_turn(_KEEP, "x", 90)) == "--orient keep --rotate x=90"
    assert om.flags(om.with_turn(om.DEFAULT_REQUEST, "x", 90)) == "--rotate x=90"


def _loaded(tmp_path, mesh=None, name="part.stl"):
    return om.load_pose_model(_stl(tmp_path, mesh, name))


def test_editor_opens_on_the_default_pose(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path))
    assert ed.request == om.DEFAULT_REQUEST and ed.plan.face == 1
    assert ed.result() == om.DEFAULT_REQUEST


def test_next_face_from_exported_goes_to_face_one(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path), _KEEP)
    assert ed.plan.face is None or ed.plan.face != 1
    ed.next_face()
    assert ed.request.face == 1
    assert ed.result() == OrientRequest(face=1)


def test_next_face_from_auto_moves_past_face_one(tmp_path):
    # Auto already shows face 1, so f goes on to the next one.
    ed = om.PoseEditor(_loaded(tmp_path, box(60, 40, 3)))
    assert ed.plan.face == 1
    ed.next_face()
    assert ed.request.face == 2


def test_prev_face_goes_to_last_and_cycles_wrap(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path))
    n = ed.face_count
    assert n > 1
    ed.next_face(-1)
    assert ed.request.face == n
    ed.next_face()
    assert ed.request.face == 1
    ed.next_face(-1)
    assert ed.request.face == n
    ed.next_face(1)
    assert ed.request.face == 1


def test_turn_auto_reset_and_view(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path))
    ed.turn("z", 90)
    assert ed.request.rotations == (("z", 90.0),) and ed.request.mode == "auto"
    ed.auto()
    assert ed.request == om.DEFAULT_REQUEST
    ed.reset()
    assert ed.result() == _KEEP
    assert ed.describe() == "as exported"
    seen = [ed.view]
    for _ in range(len(om.VIEW_ORDER)):
        ed.cycle_view()
        seen.append(ed.view)
    assert seen[0] == seen[-1]
    assert set(seen) == set(om.VIEW_ORDER)


def test_result_is_always_the_pose_on_screen(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path))
    ed.turn("z", 90)
    ed.turn("z", -90)
    assert ed.result() == om.DEFAULT_REQUEST
    ed.reset()
    assert ed.result() == _KEEP


def test_facts_say_how_the_pose_turned(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path))
    assert dict(ed.facts())["Turned"].endswith("about X")
    ed.reset()
    assert dict(ed.facts())["Turned"] == "no, as exported"


def test_facts_note_row_for_edge_rest_and_cli_row(tmp_path):
    mesh = box(10, 10, 10).rotated(rotation_about("x", 45))
    mesh = mesh.translated((0.0, 0.0, -min(mesh.zs)))
    ed = om.PoseEditor(_loaded(tmp_path, mesh))
    assert "Note" not in dict(ed.facts())  # auto lays it down
    ed.reset()
    rows = dict(ed.facts())
    assert "Note" in rows
    assert rows["CLI"] == "--orient keep"
    ed.next_face()
    rows = dict(ed.facts())
    assert "Note" not in rows
    assert rows["CLI"] == om.flags(ed.request) == "--face 1"
    ed.turn("z", 15)
    assert dict(ed.facts())["CLI"] == "--face 1 --rotate z=15"


def test_facts_plain_box_has_no_note(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path, box(20, 20, 20)))
    rows = dict(ed.facts())
    assert "Note" not in rows
    assert rows["Stands"] == "yes"


def test_face_rows_flag_current_and_fit_panel(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path), _KEEP)
    ed.next_face()
    rows = ed.face_rows()
    assert len(rows) == ed.face_count
    assert [n for n, (cur, _l) in enumerate(rows, 1) if cur] == [1]
    assert all(len(line) <= 38 for _c, line in rows)
    assert "auto" in rows[0][1]
    assert len(om.FACE_HEADER) <= 38


def test_face_rows_tags_exported_pose(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path, box(60, 40, 3)))
    assert "auto" in ed.face_rows()[0][1]


def test_start_request_with_missing_face_falls_back(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path), OrientRequest(face=999))
    assert ed.request == om.DEFAULT_REQUEST


def test_start_request_with_valid_face_is_kept(tmp_path):
    ed = om.PoseEditor(_loaded(tmp_path), OrientRequest(face=2))
    assert ed.request.face == 2


def test_load_pose_model_refuses_sliced_3mf(tmp_path):
    with pytest.raises(MeshError, match="already sliced"):
        om.load_pose_model(_sliced_3mf(tmp_path))


def test_load_pose_model_refuses_two_build_items(tmp_path):
    path = write_3mf(tmp_path / "two.3mf", {"1": box()}, [("1", None), ("1", None)])
    with pytest.raises(MeshError, match="exactly one"):
        om.load_pose_model(path)


def test_load_pose_model_refuses_unsupported_extension(tmp_path):
    p = tmp_path / "model.txt"
    p.write_text("x", encoding="utf-8")
    with pytest.raises(MeshError, match="can turn"):
        om.load_pose_model(str(p))


# --- model_view --------------------------------------------------------------


def _img(width, height, fn):
    img = Image.blank(width, height)
    for y in range(height):
        for x in range(width):
            r, g, b = fn(x, y)
            o = 3 * (y * width + x)
            img.pixels[o : o + 3] = bytes((r, g, b))
    return img


@pytest.mark.parametrize("height", [1, 2, 3, 4, 5])
def test_half_blocks_shape(height):
    text = half_blocks(_img(4, height, lambda x, y: (10 * y, 0, 0)))
    lines = text.plain.split("\n")
    assert len(lines) == (height + 1) // 2
    assert all(len(line) == 4 for line in lines)
    assert set(text.plain) <= {"▀", "\n"}


def test_half_blocks_upper_is_foreground_lower_is_background():
    text = half_blocks(_img(1, 2, lambda x, y: (255, 0, 0) if y == 0 else (0, 0, 255)))
    style = text.spans[0].style
    assert style.color.get_truecolor().hex == "#ff0000"
    assert style.bgcolor.get_truecolor().hex == "#0000ff"


def test_half_blocks_odd_last_row_pairs_with_itself():
    text = half_blocks(_img(1, 3, lambda x, y: (0, 255, 0) if y == 2 else (9, 9, 9)))
    style = text.spans[-1].style
    assert style.color.get_truecolor().hex == "#00ff00"
    assert style.bgcolor.get_truecolor().hex == "#00ff00"


@pytest.mark.parametrize("height", [1, 2, 3, 4, 5, 6])
def test_half_blocks_equivalence_and_runs(height, monkeypatch):
    from rich.style import Style

    # Pattern with multi-cell runs, repeated runs across rows, and single-cell transitions.
    palette = [(12, 34, 56), (12, 34, 56), (200, 100, 50), (200, 100, 50), (200, 100, 50), (9, 8, 7), (12, 34, 56)]
    img = _img(len(palette), height, lambda x, y: palette[(x + y // 2) % len(palette)])

    # Reference implementation using Image.get() and fresh Style() per cell.
    want = Text(no_wrap=True, overflow="crop")
    for y in range(0, img.height, 2):
        lower_y = y + 1 if y + 1 < img.height else y
        run_style = None
        run = 0
        for x in range(img.width):
            top = img.get(x, y)
            bottom = img.get(x, lower_y)
            style = Style(
                color=f"#{top[0]:02x}{top[1]:02x}{top[2]:02x}",
                bgcolor=f"#{bottom[0]:02x}{bottom[1]:02x}{bottom[2]:02x}",
            )
            if style == run_style:
                run += 1
                continue
            if run:
                want.append("▀" * run, run_style)
            run_style, run = style, 1
        if run:
            want.append("▀" * run, run_style)
        if y + 2 < img.height:
            want.append("\n")

    monkeypatch.setattr(Image, "get", lambda *_args, **_kwargs: pytest.fail("half_blocks must not call Image.get"))
    got = half_blocks(img)
    assert got.plain == want.plain
    assert [(s.start, s.end, s.style) for s in got.spans] == [(s.start, s.end, s.style) for s in want.spans]


def test_draw_model_sized_to_cells():
    text = draw_model(box(10, 10, 10), rotation_about("z", 0), 20, 6)
    assert isinstance(text, Text)
    lines = text.plain.split("\n")
    assert len(lines) == 6
    assert all(len(line) == 20 for line in lines)
    tiny = draw_model(box(10, 10, 10), rotation_about("z", 0), 0, 0)
    assert len(tiny.plain.split("\n")) == 1
    assert len(tiny.plain) == 2


# --- services ----------------------------------------------------------------


def test_needs_fetch(tmp_path):
    assert needs_fetch("https://example.com/a.stl")
    assert needs_fetch("http://example.com/a")
    assert needs_fetch(str(tmp_path / "a.zip"))
    assert needs_fetch(str(tmp_path / "A.ZIP"))
    assert not needs_fetch(str(tmp_path / "a.stl"))


def test_carry_fetched_model_moves_inside_old_workdir(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    model = old / "m.stl"
    model.write_text("x", encoding="utf-8")
    moved = carry_fetched_model(str(model), str(old), str(new))
    assert moved == os.path.join(str(new), "m.stl")
    assert os.path.isfile(moved)
    assert not model.exists()


def test_carry_fetched_model_outside_or_missing(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    outside = tmp_path / "local.stl"
    outside.write_text("x", encoding="utf-8")
    assert carry_fetched_model(str(outside), str(old), str(new)) is None
    assert outside.exists()
    assert carry_fetched_model(str(old / "gone.stl"), str(old), str(new)) is None


def test_pipeline_fetch_success(tmp_path):
    dl = _downloader()
    svc = PipelineService(GoSteps(download=dl))
    work = tmp_path / "w"
    work.mkdir()
    res = svc.fetch(_args(), source="https://example.com/x.stl", workdir=str(work))
    assert res.ok
    assert res.model_path == os.path.join(str(work), "dl.stl")
    assert len(dl.calls) == 1


def test_pipeline_fetch_failure(tmp_path):
    svc = PipelineService(GoSteps(download=Recorder(raises=BambuError("no route", exit_code=4))))
    work = tmp_path / "w"
    work.mkdir()
    res = svc.fetch(_args(), source="https://example.com/x.stl", workdir=str(work))
    assert not res.ok
    assert "no route" in res.error
    assert work.exists()


def test_pipeline_fetch_unexpected_error(tmp_path):
    svc = PipelineService(GoSteps(download=Recorder(raises=OSError("disk gone"))))
    res = svc.fetch(_args(), source="https://example.com/x.stl", workdir=str(tmp_path))
    assert not res.ok
    assert res.error


def test_load_pose_model_step_success_names_after_step(tmp_path):
    step = tmp_path / "widget.step"
    step.write_text("ISO-10303", encoding="utf-8")
    conv_dir = tmp_path / "conv"
    conv_dir.mkdir()
    seen = []

    def convert(path):
        seen.append(path)
        out = conv_dir / "tmp123.stl"
        write_stl(str(out), box(10, 10, 10))
        return str(out), True

    svc = PipelineService(GoSteps(), convert_step=convert)
    loaded, error = svc.load_pose_model(str(step))
    assert error is None
    assert loaded.name == "widget.step"
    assert seen == [str(step)]
    # The converted STEP directory is cached for reuse across prepare/preview/orient
    # until invalidated, replaced, or closed.
    assert conv_dir.exists()
    svc.close()
    assert not conv_dir.exists()


def test_load_pose_model_step_converter_failure(tmp_path):
    step = tmp_path / "widget.stp"
    step.write_text("x", encoding="utf-8")
    svc = PipelineService(GoSteps(), convert_step=lambda path: (None, False))
    loaded, error = svc.load_pose_model(str(step))
    assert loaded is None
    assert "STEP" in error


def test_load_pose_model_unreadable_stl(tmp_path):
    bad = tmp_path / "bad.stl"
    bad.write_text("solid x\nendsolid x\n", encoding="utf-8")
    loaded, error = PipelineService(GoSteps()).load_pose_model(str(bad))
    assert loaded is None
    assert isinstance(error, str) and error


def test_load_pose_model_missing_file(tmp_path):
    loaded, error = PipelineService(GoSteps()).load_pose_model(str(tmp_path / "nope.stl"))
    assert loaded is None
    assert error


def _prepare(svc, tmp_path, workdir, model_path):
    return svc.prepare(
        _args(),
        source="https://example.com/x.stl",
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(workdir),
        model_path=model_path,
    )


def test_failed_reslice_keeps_workdir_with_fetched_model(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    model = work / "dl.stl"
    write_stl(str(model), box(10, 10, 10))
    svc = PipelineService(GoSteps(slice=Recorder(raises=BambuError("boom", exit_code=4))))
    res = _prepare(svc, tmp_path, work, str(model))
    assert not res.ok
    assert work.exists()
    assert model.exists()


def test_failed_slice_without_model_path_removes_workdir(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    dl = _downloader()
    svc = PipelineService(GoSteps(download=dl, slice=Recorder(raises=BambuError("boom", exit_code=4))))
    res = _prepare(svc, tmp_path, work, None)
    assert not res.ok
    assert not work.exists()


# --- pilot flows -------------------------------------------------------------


async def _orient(pilot, screen):
    screen.action_orient()
    await _settle(pilot)


async def _submit(pilot, screen):
    screen.query_one("#prepare-button", Button).press()
    await _settle(pilot)


@pytest.mark.parametrize("via", ["button", "action"])
async def test_orient_opens_screen_for_local_stl(tmp_path, via):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(
        _args(),
        _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))),
    )
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        if via == "button":
            screen.query_one("#orient-button", Button).press()
        else:
            screen.action_orient()
        await _settle(pilot)
        assert isinstance(app.screen, OrientScreen)
        assert app.screen.editor is not None
        assert "part.stl" in app.screen.query_one("#orient-view").border_title
        facts = _text(app.screen.query_one("#orient-facts", Static))
        assert "auto" in facts and "about X" in facts  # opens on the default pose
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)


async def test_o_key_opens_orient_when_input_not_focused(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        screen.set_focus(None)
        await pilot.press("ctrl+b")
        await _settle(pilot)
        assert isinstance(app.screen, OrientScreen)


async def test_face_then_enter_slices_with_that_face(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    slicer = _slicer(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        await pilot.press("f")  # auto shows face 1, so f moves on to face 2
        await _settle(pilot)
        assert app.screen.editor.request.face == 2
        assert "--face 2" in _text(app.screen.query_one("#orient-facts", Static))
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert "Orientation: face 2" in _text(screen.query_one("#orient-summary", Static))
        await _submit(pilot, screen)
        assert len(slicer.calls) == 1
        ns = slicer.calls[0]
        assert ns.face == 2
        assert ns.orient is None
        assert ns.orient_preview is False  # the TUI draws the pose itself


async def test_keys_turn_spin_auto_reset_view(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        await pilot.press("x", "x", "X")
        assert orient.editor.request.rotations == (("x", 90.0),)
        await pilot.press("y", "Y", "z", "Z")
        assert orient.editor.request.rotations == (("x", 90.0),)
        await pilot.press("right_square_bracket", "right_square_bracket", "left_square_bracket")
        assert orient.editor.request.rotations == (("x", 90.0), ("z", 15.0))
        await pilot.press("F")
        assert orient.editor.request.face == orient.editor.face_count
        await pilot.press("a")
        assert orient.editor.request.mode == "auto"
        await pilot.press("v")
        assert orient.editor.view == "front"
        await pilot.press("0")
        assert orient.editor.result() == OrientRequest(mode="keep")
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert _text(screen.query_one("#orient-summary", Static)) == "Orientation: as exported"
        assert screen.orientation == OrientRequest(mode="keep")


async def test_turns_reach_slicer_as_rotate(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    slicer = _slicer(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        await pilot.press("z", "enter")
        await _settle(pilot)
        await _submit(pilot, screen)
        ns = slicer.calls[0]
        assert ns.rotate == [("z", 90.0)]
        assert ns.face is None


async def test_escape_keeps_previous_pose(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        await pilot.press("f", "enter")
        await _settle(pilot)
        assert screen.orientation.face == 2
        await _orient(pilot, screen)
        assert app.screen.editor.request.face == 2  # reopened on the chosen pose
        await pilot.press("f", "escape")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert screen.orientation.face == 2
        assert "face 2" in _text(screen.query_one("#orient-summary", Static))


def test_cancelled_sentinel_repr():
    assert repr(CANCELLED) == "CANCELLED"


async def test_changing_pose_after_prepare_clears_preview(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    slicer = _slicer(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        assert screen.result is not None
        assert not screen.query_one("#print-button", Button).disabled
        assert _text(screen.query_one("#preview", Static))
        await _orient(pilot, screen)
        await pilot.press("f", "enter")
        await _settle(pilot)
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled
        assert _text(screen.query_one("#preview", Static)) == ""
        assert "prepare again" in _text(screen.query_one("#prepare-status", Static))


async def test_unchanged_pose_keeps_preview(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        await _orient(pilot, screen)
        await pilot.press("enter")
        await _settle(pilot)
        assert screen.result is not None
        assert not screen.query_one("#print-button", Button).disabled


async def test_url_source_fetched_once_and_reused(tmp_path):
    _install_ready_settings(tmp_path)
    dl = _downloader()
    slicer = _slicer(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=dl, slice=slicer)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = "https://example.com/model.stl"
        await _orient(pilot, screen)
        assert isinstance(app.screen, OrientScreen)
        assert len(dl.calls) == 1
        await pilot.press("f", "enter")
        await _settle(pilot)
        first_workdir = screen._workdir
        assert first_workdir and os.path.isdir(first_workdir)
        await _submit(pilot, screen)
        assert len(dl.calls) == 1
        assert len(slicer.calls) == 1
        assert slicer.calls[0].face == 2
        assert screen.result is not None
        # Second prepare: still one download, and the first workdir is replaced.
        await _submit(pilot, screen)
        assert len(dl.calls) == 1
        assert len(slicer.calls) == 2
        assert screen.result is not None
        assert screen._workdir != first_workdir or not os.path.isdir(first_workdir)
        assert os.path.isdir(screen._workdir)


async def test_url_second_prepare_removes_first_workdir(tmp_path):
    _install_ready_settings(tmp_path)
    dl = _downloader()
    app = PlateApp(_args(), _deps(GoSteps(download=dl, slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = "https://example.com/model.stl"
        await _submit(pilot, screen)
        first = screen._workdir
        assert os.path.isdir(first)
        await _submit(pilot, screen)
        assert len(dl.calls) == 1
        assert screen._workdir != first
        assert not os.path.exists(first)


async def test_url_fetch_failure_shows_status(tmp_path):
    _install_ready_settings(tmp_path)
    dl = Recorder(raises=BambuError("no route to host", exit_code=4))
    app = PlateApp(_args(), _deps(GoSteps(download=dl, slice=Recorder())))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = "https://example.com/model.stl"
        await _orient(pilot, screen)
        assert isinstance(app.screen, PrepareScreen)
        assert "no route to host" in _text(screen.query_one("#prepare-status", Static))
        assert not screen.query_one("#prepare-button", Button).disabled


async def test_presliced_result_disables_orient_button(tmp_path):
    _install_ready_settings(tmp_path)
    ready = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = ready
        await _submit(pilot, screen)
        assert screen.result is not None
        assert screen.query_one("#orient-button", Button).disabled
        assert "orientation is fixed" in _text(screen.query_one("#orient-summary", Static))
        screen.action_orient()
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert slicer.calls == []


async def test_changing_source_drops_pose(tmp_path):
    _install_ready_settings(tmp_path)
    a = _stl(tmp_path, name="a.stl")
    b = _stl(tmp_path, box(20, 20, 20), name="b.stl")
    slicer = _slicer(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = a
        await _orient(pilot, screen)
        await pilot.press("f", "enter")
        await _settle(pilot)
        assert screen.orientation is not None
        screen.query_one("#source-input", Input).value = b
        await _submit(pilot, screen)
        assert screen.orientation is None
        ns = slicer.calls[0]
        assert ns.face is None
        assert ns.orient is None  # the default pose
        assert _text(screen.query_one("#orient-summary", Static)) == ""


async def test_unloadable_model_shows_error_and_enter_keeps_pose(tmp_path):
    _install_ready_settings(tmp_path)
    bad = tmp_path / "bad.stl"
    bad.write_text("solid x\nendsolid x\n", encoding="utf-8")
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder())))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = str(bad)
        screen.orientation = OrientRequest(face=2)
        screen._orientation_source = str(bad)
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        assert orient.editor is None
        assert "Esc" in _text(orient.query_one("#orient-facts", Static))
        await pilot.press("f", "x")  # ignored without a model
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert screen.orientation == OrientRequest(face=2)


async def test_unloadable_model_disables_pose_buttons_and_focuses_cancel(tmp_path):
    _install_ready_settings(tmp_path)
    bad = tmp_path / "bad.stl"
    bad.write_text("solid x\nendsolid x\n", encoding="utf-8")
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder())))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = str(bad)
        screen.orientation = OrientRequest(face=1)
        screen._orientation_source = str(bad)
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        assert orient.editor is None

        cancel_btn = orient.query_one("#orient-cancel", Button)
        assert cancel_btn.disabled is False
        assert orient.focused is cancel_btn
        for button in orient.query("#orient-controls Button"):
            if button.id != "orient-cancel":
                assert button.disabled is True, button.id
        assert orient.query_one("#orient-use", Button).disabled is True

        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert screen.orientation == OrientRequest(face=1)


async def test_orient_screen_narrow_stacks_and_keeps_view_visible(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(70, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)

        body = orient.query_one("#orient-body")
        view = orient.query_one("#orient-view")
        side = orient.query_one("#orient-side")
        assert body.has_class("narrow") is True
        assert view.outer_size.width > 0
        assert view.outer_size.height > 0
        assert side.region.y >= view.region.bottom
        assert "\u2580" in _text(view)

        await pilot.resize_terminal(100, 30)
        await _settle(pilot)
        assert body.has_class("narrow") is False
        assert side.region.x >= view.region.right

        await pilot.resize_terminal(70, 24)
        await _settle(pilot)
        assert body.has_class("narrow") is True
        assert view.outer_size.width > 0
        assert view.outer_size.height > 0


async def test_orientation_row_in_preview(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    summary = {"mode": "face", "face": 1, "rotations": ["z=15"], "height_mm": 3.0, "stable": True}
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path, summary))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        preview = _text(screen.query_one("#preview", Static))
        assert "Orientation" in preview
        assert "face 1, z+15°" in preview
        assert "3.0 mm tall" in preview


_TURNED = {
    "mode": "auto",
    "changed": True,
    "face": 1,
    "rotations": [],
    "turned": "-90° about X",
    "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]],
    "height_mm": 3.0,
    "stable": True,
}


async def _prepared_with(tmp_path, summary, source=None):
    """Prepare a local STL whose (fake) slice reports ``summary``; return (app, screen) inside run_test."""
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path, summary))))
    return app, source or _stl(tmp_path)


async def test_prepare_draws_the_auto_pose_and_says_how_it_turned(tmp_path):
    app, stl = await _prepared_with(tmp_path, _TURNED)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        await _settle(pilot)
        view = screen.query_one("#pose-view")
        assert view.has_class("shown") and view.display
        assert "\u2580" in _text(view)
        line = screen.query_one("#pose-line", Static)
        assert _text(line) == "Auto turned this model -90° about X · ctrl+b, then 0, keeps the file's orientation"
        assert not line.has_class("warning")
        # Before anything can be confirmed: the print button is below the picture.
        assert not screen.query_one("#print-button", Button).disabled


async def test_pose_picture_goes_when_the_pose_changes(tmp_path):
    app, stl = await _prepared_with(tmp_path, _TURNED)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        await _orient(pilot, screen)
        await pilot.press("0", "enter")
        await _settle(pilot)
        assert not screen.query_one("#pose-view").has_class("shown")
        assert _text(screen.query_one("#pose-line", Static)) == ""


async def test_kept_pose_on_an_edge_warns_by_the_picture(tmp_path):
    summary = {"mode": "keep", "rotations": [], "height_mm": 14.0, "stable": False, "warning": "rests on a point"}
    app, stl = await _prepared_with(tmp_path, summary)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        line = screen.query_one("#pose-line", Static)
        assert line.has_class("warning")
        assert "ctrl+b, then a" in _text(line)
        # No rotation reported: nothing to draw, the line still says it.
        assert not screen.query_one("#pose-view").has_class("shown")


async def test_presliced_result_shows_no_pose(tmp_path):
    _install_ready_settings(tmp_path)
    ready = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder())))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = ready
        await _submit(pilot, screen)
        assert not screen.query_one("#pose-view").has_class("shown")
        assert _text(screen.query_one("#pose-line", Static)) == ""


async def test_failed_prepare_clears_the_pose(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    calls = {"n": 0}
    sliced = _sliced_3mf(tmp_path)

    def run(_ns):
        from bambu_cli.slicer import SliceResult

        calls["n"] += 1
        if calls["n"] > 1:
            raise BambuError("slicer fell over", exit_code=4)
        return SliceResult(sliced, orientation=_TURNED)

    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder(side_effect=run))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _submit(pilot, screen)
        assert screen.query_one("#pose-view").has_class("shown")
        await _submit(pilot, screen)
        assert "slicer fell over" in _text(screen.query_one("#prepare-status", Static))
        assert not screen.query_one("#pose-view").has_class("shown")


@pytest.mark.parametrize(
    ("summary", "line", "warns"),
    [
        (None, None, None),
        ({"mode": "keep", "presliced": True}, None, None),
        (_TURNED, "Auto turned this model -90° about X · ctrl+b, then 0, keeps the file's orientation", False),
        (
            {"mode": "auto", "turned": None, "rotations": [], "stable": True},
            "Auto: it already lies on its best face, as exported · ctrl+b changes it",
            False,
        ),
        (
            {"mode": "auto", "turned": "90° about Y", "rotations": [], "stable": False},
            "Auto turned this model 90° about Y · ctrl+b, then 0, keeps the file's orientation · it may tip over",
            True,
        ),
        ({"mode": "keep", "rotations": [], "stable": True}, "As exported · ctrl+b changes it", False),
        ({"mode": "keep", "rotations": [], "stable": False}, "As exported · it may tip over · ctrl+b changes it", True),
        (
            {"mode": "keep", "rotations": [], "stable": False, "warning": "rests on a point"},
            "As exported it rests on a point or an edge · ctrl+b, then a, lays it on its best face",
            True,
        ),
        (
            {"mode": "keep", "warning": "two.3mf places 2 objects"},
            "Auto could not read this model, so it is sliced as exported.",
            True,
        ),
        (
            {"mode": "face", "face": 2, "rotations": ["z=15"], "turned": "15° about Z", "stable": True},
            "Face 2 + z=15: turned 15° about Z from the file · ctrl+b changes it",
            False,
        ),
        (
            {"mode": "keep", "rotations": ["x=0"], "turned": None, "stable": True},
            "As exported + x=0: the file's own pose · ctrl+b changes it",
            False,
        ),
        (
            {"mode": "auto", "rotations": ["x=90"], "turned": "90° about X", "stable": True},
            "Auto + x=90: turned 90° about X from the file · ctrl+b changes it",
            False,
        ),
    ],
)
def test_pose_line(summary, line, warns):
    said = om.pose_line(summary)
    if line is None:
        assert said is None
    else:
        assert said == (line, warns)


def test_load_pose_model_is_cached_until_the_file_changes(tmp_path):
    svc = PipelineService(GoSteps())
    path = _stl(tmp_path)
    first, _ = svc.load_pose_model(path)
    again, _ = svc.load_pose_model(path)
    assert first is not None and again is first
    write_stl(path, box(20, 20, 20))
    os.utime(path, ns=(1, 1))
    changed, _ = svc.load_pose_model(path)
    assert changed is not first and changed.mesh.triangle_count == 12
    missing, error = svc.load_pose_model(str(tmp_path / "gone.stl"))
    assert missing is None and error


def test_tuideps_get_pipeline_reuses_pose_cache(tmp_path):
    deps = TuiDeps()
    path = _stl(tmp_path)
    first, err1 = deps.get_pipeline().load_pose_model(path)
    again, err2 = deps.get_pipeline().load_pose_model(path)
    assert err1 is None and err2 is None
    assert first is not None and again is first


def test_tuideps_pose_cache_invalidates_on_file_edit_and_is_thread_safe(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    assert TuiDeps() == TuiDeps()
    assert "_pipeline_lock" not in repr(TuiDeps())

    deps = TuiDeps()
    workers = 8
    barrier = threading.Barrier(workers)

    def _get(_: int) -> PipelineService:
        barrier.wait()
        return deps.get_pipeline()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pipelines = list(pool.map(_get, range(workers)))
    assert len({id(p) for p in pipelines}) == 1
    assert isinstance(pipelines[0], PipelineService)

    path = _stl(tmp_path)
    first, _ = deps.get_pipeline().load_pose_model(path)
    assert first is not None
    write_stl(path, box(20, 20, 20))
    os.utime(path, ns=(1, 1))
    changed, _ = deps.get_pipeline().load_pose_model(path)
    assert changed is not None and changed is not first and changed.mesh.triangle_count == 12


def test_draw_views_side_by_side_with_captions():
    from bambu_cli.tui.widgets.model_view import draw_views

    text = draw_views(box(20, 20, 5), ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)), 40, 6)
    lines = text.plain.split("\n")
    assert len(lines) == 6
    assert lines[-1].startswith("from above") and "from the front" in lines[-1]
    # Two 19-cell pictures and a 2-cell gap on every picture row.
    assert all(len(line) == 40 for line in lines[:-1])
    assert all(line[19:21] == "  " for line in lines[:-1])


def test_draw_model_paints_the_requested_backdrop():
    text = draw_model(box(10, 10, 10), rotation_about("z", 0), 20, 6, background=(246, 248, 250))
    corner = text.spans[0].style
    assert corner.color.get_truecolor() == (246, 248, 250)
    assert corner.bgcolor.get_truecolor() == (246, 248, 250)


async def test_model_view_backdrop_follows_a_light_theme():
    from textual.app import App

    from bambu_cli.mesh.render import BACKGROUND
    from bambu_cli.tui.theme import THEMES
    from bambu_cli.tui.widgets.model_view import ModelView

    class Host(App):
        def compose(self):
            yield ModelView(id="m")

    app = Host()
    for theme in THEMES:
        app.register_theme(theme)
    app.theme = "platecli"
    async with app.run_test() as pilot:
        await pilot.pause()
        view = app.query_one("#m", ModelView)
        # Dark keeps the renderer's own backdrop, the same picture as `plate preview`.
        assert view.backdrop() == BACKGROUND
        app.theme = "platecli-light"
        await pilot.pause()
        backdrop = view.backdrop()
        assert backdrop == tuple(view.background_colors[1].rgb)
        assert min(backdrop) > 200  # a pale backdrop, not a black box on a light screen


async def test_model_view_redraws_on_theme_switch():
    from textual.app import App

    from bambu_cli.mesh.render import BACKGROUND
    from bambu_cli.tui.theme import THEMES
    from bambu_cli.tui.widgets.model_view import ModelView

    class Host(App):
        DEFAULT_CSS = "ModelView { width: 40; height: 10; }"

        def compose(self):
            yield ModelView(id="single")
            yield ModelView(id="multi")

    app = Host()
    for theme in THEMES:
        app.register_theme(theme)
    app.theme = "platecli"
    mesh = box(20, 20, 10)
    rot = rotation_about("z", 0)
    async with app.run_test(size=(80, 30)) as pilot:
        await pilot.pause()
        single = app.query_one("#single", ModelView)
        multi = app.query_one("#multi", ModelView)
        single.show_model(mesh, rot)
        multi.show_views(mesh, rot)
        await pilot.pause()

        assert single._rendered_backdrop == BACKGROUND
        assert multi._rendered_backdrop == BACKGROUND
        assert single.content.spans[0].style.bgcolor.get_truecolor() == BACKGROUND
        assert multi.content.spans[0].style.bgcolor.get_truecolor() == BACKGROUND

        app.theme = "platecli-light"
        await pilot.pause()
        await pilot.pause()

        light_bg = single.backdrop()
        assert min(light_bg) > 200
        assert single._rendered_backdrop == light_bg
        assert multi._rendered_backdrop == multi.backdrop()
        assert single.content.spans[0].style.bgcolor.get_truecolor() == light_bg
        assert multi.content.spans[0].style.bgcolor.get_truecolor() == multi.backdrop()

        app.theme = "platecli"
        await pilot.pause()
        await pilot.pause()

        assert single._rendered_backdrop == BACKGROUND
        assert multi._rendered_backdrop == BACKGROUND
        assert single.content.spans[0].style.bgcolor.get_truecolor() == BACKGROUND
        assert multi.content.spans[0].style.bgcolor.get_truecolor() == BACKGROUND


def test_pose_editor_queue_helpers_defer_planning_and_apply_plan(tmp_path, monkeypatch):
    from bambu_cli.mesh import plan_orientation as real_plan

    loaded = _loaded(tmp_path, box(60, 40, 3))
    ed = om.PoseEditor(loaded)
    initial_plan = ed.plan
    assert ed.planned_request == om.DEFAULT_REQUEST

    # Queue helpers must not invoke plan_orientation.
    monkeypatch.setattr(
        om, "plan_orientation", lambda *_a, **_kw: pytest.fail("queue helper must not call plan_orientation")
    )

    ed.queue_turn("z", 15.0)
    assert ed.request == OrientRequest(mode="auto", rotations=(("z", 15.0),))
    assert ed.planned_request == om.DEFAULT_REQUEST
    assert ed.plan is initial_plan

    # Pressing f/F while a rotation plan is pending falls back cleanly to face 1 / last face.
    ed.queue_next_face(1)
    assert ed.request == OrientRequest(face=1)
    ed.queue_turn("z", 15.0)
    ed.queue_auto()
    ed.queue_turn("z", 15.0)
    ed.queue_next_face(-1)
    assert ed.request == OrientRequest(face=ed.face_count)

    ed.queue_auto()
    assert ed.request == OrientRequest(mode="auto")
    ed.queue_reset()
    assert ed.request == OrientRequest(mode="keep")

    new_plan = real_plan(loaded.mesh, ed.request, loaded.analyzer)
    ed.apply_plan(ed.request, new_plan)
    assert ed.plan is new_plan
    assert ed.planned_request == OrientRequest(mode="keep")


def test_analyzer_concurrent_plan_orientation_is_thread_safe(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from bambu_cli.mesh import plan_orientation as real_plan

    loaded = _loaded(tmp_path, box(30, 20, 10))
    requests = [OrientRequest(mode="auto", rotations=(("z", float(15 * (i % 6))),)) for i in range(12)]
    barrier = threading.Barrier(len(requests))

    def _run(req: OrientRequest):
        barrier.wait()
        return real_plan(loaded.mesh, req, loaded.analyzer)

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        plans = list(pool.map(_run, requests))
    assert len(plans) == len(requests)
    for req, plan in zip(requests, plans, strict=True):
        expected = real_plan(loaded.mesh, req, loaded.analyzer)
        assert plan.rotation == expected.rotation
        assert plan.translation == expected.translation


async def test_orient_screen_runs_plan_orientation_off_main_thread(tmp_path, monkeypatch):
    import threading

    import bambu_cli.tui.screens.orient as orient_screen_mod
    from bambu_cli.mesh import plan_orientation as real_plan

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    main_tid = threading.main_thread().ident
    plan_calls: list[tuple[OrientRequest, int | None]] = []

    def tracking_plan(mesh, request, analyzer=None):
        plan_calls.append((request, threading.get_ident()))
        return real_plan(mesh, request, analyzer)

    monkeypatch.setattr(om, "plan_orientation", tracking_plan)
    monkeypatch.setattr(orient_screen_mod, "plan_orientation", tracking_plan)

    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        # Reopen with a custom saved pose: PoseEditor init must run in _load_worker.
        custom = OrientRequest(mode="auto", rotations=(("z", 15.0),))
        screen.orientation = custom
        screen._orientation_source = stl
        await _orient(pilot, screen)
        assert isinstance(app.screen, OrientScreen)
        assert len(plan_calls) == 1
        assert plan_calls[0][0] == custom
        assert plan_calls[0][1] != main_tid

        # View-only change (v) must NOT re-run plan_orientation when already planned.
        before_view = len(plan_calls)
        await pilot.press("v")
        await _settle(pilot)
        assert len(plan_calls) == before_view

        # Rotation, face, auto, and reset keypresses must plan on background threads.
        for key in ("right_square_bracket", "x", "f", "a", "0"):
            await pilot.press(key)
            await _settle(pilot)
        assert len(plan_calls) >= before_view + 5
        assert all(tid != main_tid for _, tid in plan_calls)


async def test_rapid_keypresses_coalesce_drop_stale_workers_and_preserve_view(tmp_path, monkeypatch):
    import threading

    import bambu_cli.tui.screens.orient as orient_screen_mod
    from bambu_cli.mesh import plan_orientation as real_plan

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    first_spin = OrientRequest(mode="auto", rotations=(("z", 15.0),))
    entered_first_spin = threading.Event()
    release_first_spin = threading.Event()
    drawn_rotations: list[tuple[str, object]] = []
    real_draw = orient_screen_mod.draw_model

    def gated_plan(mesh, request, analyzer=None):
        if request == first_spin and not entered_first_spin.is_set():
            entered_first_spin.set()
            release_first_spin.wait(timeout=5.0)
        return real_plan(mesh, request, analyzer)

    def tracking_draw(mesh, rotation, columns, rows, *, view="iso", background=None):
        drawn_rotations.append((view, rotation))
        return real_draw(mesh, rotation, columns, rows, view=view, background=background)

    monkeypatch.setattr(orient_screen_mod, "plan_orientation", gated_plan)
    monkeypatch.setattr(orient_screen_mod, "draw_model", tracking_draw)

    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        drawn_rotations.clear()

        # First spin blocks in the worker; rapid spins + view change arrive while it is in flight.
        await pilot.press("right_square_bracket")
        assert entered_first_spin.wait(timeout=5.0)
        await pilot.press("right_square_bracket", "right_square_bracket", "v")
        expected_req = OrientRequest(mode="auto", rotations=(("z", 45.0),))
        assert orient.editor is not None
        assert orient.editor.request == expected_req
        assert orient.editor.view == "front"

        # Release the superseded first-spin worker and settle.
        release_first_spin.set()
        await _settle(pilot)

        # Superseded worker did not overwrite the latest plan or view, and skipped drawing.
        expected_plan = real_plan(orient.editor.loaded.mesh, expected_req, orient.editor.loaded.analyzer)
        assert orient.editor.planned_request == expected_req
        assert orient.editor.plan.rotation == expected_plan.rotation
        assert orient.editor.view == "front"
        assert drawn_rotations[-1] == ("front", expected_plan.rotation)
        stale_plan = real_plan(orient.editor.loaded.mesh, first_spin, orient.editor.loaded.analyzer)
        assert all(rot != stale_plan.rotation for _, rot in drawn_rotations)
        assert "z+45°" in _text(orient.query_one("#orient-facts", Static))

        # Enter immediately returns the latest request even if a worker is still blocked.
        second_block = OrientRequest(mode="auto", rotations=(("z", 60.0),))
        entered_second = threading.Event()
        release_second = threading.Event()

        def gated_second(mesh, request, analyzer=None):
            if request == second_block and not entered_second.is_set():
                entered_second.set()
                release_second.wait(timeout=5.0)
            return real_plan(mesh, request, analyzer)

        monkeypatch.setattr(orient_screen_mod, "plan_orientation", gated_second)
        await pilot.press("right_square_bracket")
        assert entered_second.wait(timeout=5.0)
        await pilot.press("right_square_bracket", "enter")
        await pilot.pause()
        assert isinstance(app.screen, PrepareScreen)
        assert screen.orientation == OrientRequest(mode="auto", rotations=(("z", 75.0),))
        release_second.set()
        await _settle(pilot)


async def test_orient_buttons_drive_every_action_via_tab_and_enter(tmp_path):
    """A keyboard-only user can complete every orientation action with Tab and Enter."""
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        assert orient.focused is orient.query_one("#orient-view")

        async def tab_to(button_id: str) -> None:
            for _ in range(20):
                await pilot.press("tab")
                await pilot.pause()
                if orient.focused is not None and orient.focused.id == button_id:
                    return
            raise AssertionError(f"Could not reach #{button_id} via Tab")

        await tab_to("orient-next-face")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.face == 2

        await tab_to("orient-prev-face")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.face == 1

        await tab_to("orient-turn-x")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.rotations == (("x", 90.0),)

        await tab_to("orient-turn-y")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.rotations == (("x", 90.0), ("y", 90.0))

        await tab_to("orient-turn-z")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.rotations == (("x", 90.0), ("y", 90.0), ("z", 90.0))

        await tab_to("orient-spin-left")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.rotations == (("x", 90.0), ("y", 90.0), ("z", 75.0))

        await tab_to("orient-spin-right")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request.rotations == (("x", 90.0), ("y", 90.0), ("z", 90.0))

        await tab_to("orient-auto")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.request == om.DEFAULT_REQUEST

        await tab_to("orient-reset")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.result() == OrientRequest(mode="keep")

        await tab_to("orient-view-btn")
        await pilot.press("enter")
        await _settle(pilot)
        assert orient.editor.view == "front"

        await tab_to("orient-use")
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert screen.orientation == OrientRequest(mode="keep")


async def test_orient_cancel_button_keeps_previous_pose(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        orient.query_one("#orient-next-face", Button).press()
        await _settle(pilot)
        assert orient.editor.request.face == 2
        orient.query_one("#orient-cancel", Button).press()
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert screen.orientation is None


async def test_orient_single_char_keys_only_fire_when_model_view_is_focused(tmp_path):
    """WCAG 2.2 SC 2.1.4: character shortcuts on OrientScreen are active only on #orient-view focus."""
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        initial_request = orient.editor.request
        initial_view = orient.editor.view

        # Move focus onto a side-panel button: single-character keys must do nothing,
        # and #orient-view drops its active focus cue.
        view = orient.query_one("#orient-view")
        orient.query_one("#orient-next-face", Button).focus()
        await pilot.pause()
        assert view.styles.border_top[0] == "round"
        assert view.border_subtitle == ""
        unfocused_cells = view.cell_size()
        for key in (
            "f",
            "F",
            "x",
            "X",
            "y",
            "Y",
            "z",
            "Z",
            "left_square_bracket",
            "right_square_bracket",
            "a",
            "0",
            "v",
        ):
            await pilot.press(key)
        await _settle(pilot)
        assert orient.editor.request == initial_request
        assert orient.editor.view == initial_view

        # Focus back on #orient-view: focus-scoped keys work again and the focus cue returns
        # without changing cell_size or losing the subtitle after _refresh_panel updates border_title.
        view.focus()
        await pilot.pause()
        assert view.styles.border_top[0] == "double"
        assert view.border_subtitle == "▸ Pose keys active"
        assert view.cell_size() == unfocused_cells
        await pilot.press("f")
        await _settle(pilot)
        assert orient.editor.request.face == 2
        assert view.border_subtitle == "▸ Pose keys active"


async def test_orient_screen_with_buttons_fits_80x24(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        assert orient.container_size.width <= 80
        side = orient.query_one("#orient-side")
        assert side.outer_size.width <= 40
        assert orient.query_one("#orient-controls").outer_size.width <= 40
        view = orient.query_one("#orient-view")
        view.focus()
        await pilot.pause()
        assert view.styles.border_top[0] == "double"
        assert view.border_subtitle == "▸ Pose keys active"
        assert view.content_size.width >= len("▸ Pose keys active")


@pytest.mark.parametrize("size", [(100, 30), (80, 24)])
async def test_orient_screen_tab_traversal_skips_scroll_container(tmp_path, size):
    """Tab and Shift+Tab cycle only between #orient-view and the 12 buttons, never focusing #orient-side."""
    from bambu_cli.tui.form_focus import FormScroll

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path))))
    async with app.run_test(size=size) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)

        side = orient.query_one("#orient-side", FormScroll)
        assert side.can_focus is False

        expected_ring = [
            "orient-view",
            "orient-next-face",
            "orient-prev-face",
            "orient-turn-x",
            "orient-turn-y",
            "orient-turn-z",
            "orient-spin-left",
            "orient-spin-right",
            "orient-auto",
            "orient-reset",
            "orient-view-btn",
            "orient-use",
            "orient-cancel",
        ]

        assert orient.focused is not None
        assert orient.focused.id == "orient-view"

        # Forward Tab ring: #orient-view -> 12 buttons -> back to #orient-view.
        seen_forward = [orient.focused.id]
        max_scroll_seen = side.scroll_y
        for _ in range(len(expected_ring)):
            await pilot.press("tab")
            await pilot.pause()
            assert orient.focused is not None
            assert orient.focused is not side
            assert orient.focused.id != "orient-side"
            seen_forward.append(orient.focused.id)
            if side.scroll_y > max_scroll_seen:
                max_scroll_seen = side.scroll_y

        assert seen_forward[:-1] == expected_ring
        assert seen_forward[-1] == "orient-view"
        if size == (80, 24):
            assert max_scroll_seen > 0

        # Reverse Shift+Tab ring: #orient-view -> 12 buttons in reverse -> back to #orient-view.
        seen_reverse = [orient.focused.id]
        for _ in range(len(expected_ring)):
            await pilot.press("shift+tab")
            await pilot.pause()
            assert orient.focused is not None
            assert orient.focused is not side
            assert orient.focused.id != "orient-side"
            seen_reverse.append(orient.focused.id)

        assert seen_reverse[:-1] == ["orient-view", *reversed(expected_ring[1:])]
        assert seen_reverse[-1] == "orient-view"

        # Pressing Tab then Enter from #orient-view activates #orient-next-face instead of dismissing.
        assert orient.editor is not None
        assert orient.editor.request == om.DEFAULT_REQUEST
        await pilot.press("tab")
        await pilot.pause()
        assert orient.focused is not None
        assert orient.focused.id == "orient-next-face"
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, OrientScreen)
        assert orient.editor.request.face == 2


# ---------------------------------------------------------------------------
# Mesh-only preview loading & STEP conversion cache
# ---------------------------------------------------------------------------


def test_load_preview_mesh_skips_analyzer_and_upgrades_on_orient(tmp_path, monkeypatch):
    """Prepare's preview loader never constructs Analyzer; OrientScreen upgrades the cached mesh once."""
    import bambu_cli.tui.orient_model as orient_model_mod

    path = _stl(tmp_path)
    load_calls = 0
    orig_load_model = orient_model_mod.load_model

    def counting_load(p: str):
        nonlocal load_calls
        load_calls += 1
        return orig_load_model(p)

    monkeypatch.setattr(orient_model_mod, "load_model", counting_load)

    analyzer_inits = 0
    rank_calls = 0
    orig_analyzer = orient_model_mod.Analyzer

    class CountingAnalyzer(orig_analyzer):
        def __init__(self, mesh):
            nonlocal analyzer_inits
            analyzer_inits += 1
            super().__init__(mesh)

        def rank(self):
            nonlocal rank_calls
            rank_calls += 1
            return super().rank()

    monkeypatch.setattr(orient_model_mod, "Analyzer", CountingAnalyzer)

    svc = PipelineService(GoSteps())
    mesh, err = svc.load_preview_mesh(path)
    assert err is None
    assert mesh is not None and mesh.triangle_count == 12
    assert load_calls == 1
    assert analyzer_inits == 0
    assert rank_calls == 0

    # Second preview call hits the cache without re-reading or ranking.
    mesh2, err2 = svc.load_preview_mesh(path)
    assert err2 is None and mesh2 is mesh
    assert load_calls == 1
    assert analyzer_inits == 0

    # Opening OrientScreen upgrades the cached mesh and ranks once without re-reading the file.
    loaded, err3 = svc.load_pose_model(path)
    assert err3 is None and loaded is not None
    assert loaded.mesh is mesh
    assert load_calls == 1
    assert analyzer_inits == 1
    assert rank_calls == 1

    # Subsequent OrientScreen open hits the pose cache directly.
    loaded2, err4 = svc.load_pose_model(path)
    assert err4 is None and loaded2 is loaded
    assert load_calls == 1
    assert analyzer_inits == 1
    assert rank_calls == 1


async def test_prepare_pose_worker_never_constructs_analyzer(tmp_path, monkeypatch):
    """Normal Prepare post-slice pose preview draws the mesh without running Analyzer."""
    import bambu_cli.tui.orient_model as orient_model_mod
    from bambu_cli.slicer.output import SliceResult
    from bambu_cli.tui.widgets.model_view import ModelView

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path, box(10, 10, 30), "tall.stl")
    sliced = _sliced_3mf(tmp_path)

    def forbidden_analyzer(*_a, **_k):
        raise AssertionError("Analyzer must not be constructed by PrepareScreen._pose_worker")

    monkeypatch.setattr(orient_model_mod, "Analyzer", forbidden_analyzer)

    def fake_slice(_ns):
        return SliceResult(
            sliced,
            orientation={
                "mode": "auto",
                "face": 1,
                "rotations": [],
                "turned": "90° about X",
                "height_mm": 10.0,
                "stable": True,
                "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]],
            },
        )

    deps = _deps(steps=GoSteps(slice=fake_slice))
    app = PlateApp(_args(), deps=deps)
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        screen.start_prepare()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        pose_view = screen.query_one("#pose-view", ModelView)
        assert pose_view.has_class("shown")
        assert "from above" in str(pose_view.render())


def test_step_prepare_preview_orient_converts_once_and_preserves_name(tmp_path):
    """Normal Prepare + preview + OrientScreen on a STEP file calls convert_step once."""
    _install_ready_settings(tmp_path)
    step = tmp_path / "bracket.step"
    step.write_text("ISO-10303-21;\n", encoding="utf-8")
    sliced = _sliced_3mf(tmp_path)
    conv_dirs: list[Path] = []
    slice_namespaces: list[argparse.Namespace] = []

    def convert(path: str):
        d = tmp_path / f"bambu_step_{len(conv_dirs)}"
        d.mkdir()
        conv_dirs.append(d)
        out = d / "bracket.stl"
        write_stl(str(out), box(10, 20, 5))
        return str(out), True

    def fake_slice(ns: argparse.Namespace):
        slice_namespaces.append(ns)
        return sliced

    svc = PipelineService(GoSteps(slice=fake_slice), convert_step=convert)
    res = svc.prepare(
        _args(),
        source=str(step),
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path / "work1"),
    )
    assert res.ok
    assert len(conv_dirs) == 1
    assert slice_namespaces[0].file == str(step)
    assert getattr(slice_namespaces[0], "_converted_step_stl", None) == str(conv_dirs[0] / "bracket.stl")
    assert ("Model", "bracket.step") in res.rows

    # Post-slice pose preview reuses the cached STEP conversion.
    mesh, err = svc.load_preview_mesh(str(step))
    assert err is None and mesh is not None
    assert len(conv_dirs) == 1

    # Opening OrientScreen after Prepare reuses the cached mesh without re-converting.
    loaded, err = svc.load_pose_model(str(step))
    assert err is None and loaded is not None
    assert loaded.name == "bracket.step"
    assert loaded.mesh is mesh
    assert len(conv_dirs) == 1

    # Re-preparing the unchanged STEP file still reuses the cached STL.
    res2 = svc.prepare(
        _args(),
        source=str(step),
        material="PETG",
        quality="standard",
        supports=False,
        workdir=str(tmp_path / "work2"),
    )
    assert res2.ok
    assert len(conv_dirs) == 1
    assert conv_dirs[0].exists()

    svc.close()
    assert not conv_dirs[0].exists()
    # close() is idempotent
    svc.close()


def test_step_orient_before_prepare_converts_once(tmp_path):
    """Opening OrientScreen before Prepare and then running Prepare calls convert_step once."""
    _install_ready_settings(tmp_path)
    step = tmp_path / "gear.stp"
    step.write_text("ISO-10303-21;\n", encoding="utf-8")
    sliced = _sliced_3mf(tmp_path)
    conv_calls = 0
    conv_dir = tmp_path / "bambu_step_orient_first"
    seen_ns: list[argparse.Namespace] = []

    def convert(path: str):
        nonlocal conv_calls
        conv_calls += 1
        conv_dir.mkdir(exist_ok=True)
        out = conv_dir / "gear.stl"
        write_stl(str(out), box(15, 15, 10))
        return str(out), True

    svc = PipelineService(GoSteps(slice=lambda ns: (seen_ns.append(ns), sliced)[1]), convert_step=convert)
    loaded, err = svc.load_pose_model(str(step))
    assert err is None and loaded is not None and loaded.name == "gear.stp"
    assert conv_calls == 1

    res = svc.prepare(
        _args(),
        source=str(step),
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path / "work"),
    )
    assert res.ok
    assert conv_calls == 1
    assert seen_ns[0].file == str(step)
    assert getattr(seen_ns[0], "_converted_step_stl", None) == str(conv_dir / "gear.stl")

    mesh, err = svc.load_preview_mesh(str(step))
    assert err is None and mesh is loaded.mesh
    assert conv_calls == 1

    svc.close()
    assert not conv_dir.exists()


def test_step_modification_and_model_switch_invalidate_and_clean_stale_dirs(tmp_path):
    """Editing a STEP file or switching models invalidates caches and deletes stale temp dirs."""
    step = tmp_path / "part.step"
    step.write_text("v1", encoding="utf-8")
    dirs: list[Path] = []

    def convert(path: str):
        d = tmp_path / f"bambu_step_{len(dirs)}"
        d.mkdir()
        dirs.append(d)
        out = d / "part.stl"
        write_stl(str(out), box(10 + len(dirs), 10, 10))
        return str(out), True

    svc = PipelineService(GoSteps(), convert_step=convert)
    mesh1, err = svc.load_preview_mesh(str(step))
    assert err is None and mesh1 is not None
    assert len(dirs) == 1 and dirs[0].exists()

    # Modify the source STEP file on disk: size and mtime change.
    step.write_text("v2-modified-content", encoding="utf-8")
    os.utime(step, ns=(2_000_000_000, 2_000_000_000))

    mesh2, err = svc.load_preview_mesh(str(step))
    assert err is None and mesh2 is not None and mesh2 is not mesh1
    assert len(dirs) == 2
    assert not dirs[0].exists()
    assert dirs[1].exists()

    # Switching to a different model (STL) replaces the single-entry cache and cleans up the STEP dir.
    other = _stl(tmp_path, box(5, 5, 5), "other.stl")
    mesh3, err = svc.load_preview_mesh(other)
    assert err is None and mesh3 is not None
    assert not dirs[1].exists()


def test_step_deleted_file_and_missing_cached_stl_cleanup(tmp_path):
    """Deleting a cached STEP file cleans its temp dir; deleting the cached STL triggers clean re-conversion."""
    step = tmp_path / "removable.step"
    step.write_text("v1", encoding="utf-8")
    dirs: list[Path] = []

    def convert(path: str):
        if not os.path.isfile(path):
            return None, False
        d = tmp_path / f"bambu_step_rec_{len(dirs)}"
        d.mkdir()
        dirs.append(d)
        out = d / "removable.stl"
        write_stl(str(out), box(10, 10, 10))
        return str(out), True

    svc = PipelineService(GoSteps(), convert_step=convert)
    loaded, err = svc.load_pose_model(str(step))
    assert err is None and loaded is not None
    assert len(dirs) == 1 and dirs[0].exists()

    # Remove the cached STL externally while keeping the STEP file unchanged,
    # then force a preview reload by clearing preview cache (simulating prepare).
    (dirs[0] / "removable.stl").unlink()
    stl_path, conv_err, uncached = svc._ensure_step_stl(str(step))
    assert conv_err is None and uncached is None and stl_path is not None
    assert len(dirs) == 2
    assert not dirs[0].exists() and dirs[1].exists()

    # Deleting the source STEP file on disk invalidates all caches and removes the temp dir.
    step.unlink()
    missing, miss_err = svc.load_pose_model(str(step))
    assert missing is None and miss_err
    assert not dirs[1].exists()


def test_step_prepare_conversion_failure_aborts_without_slicing(tmp_path):
    """When STEP conversion fails in PipelineService.prepare, slice is not called and error is returned."""
    _install_ready_settings(tmp_path)
    step = tmp_path / "broken.step"
    step.write_text("bad", encoding="utf-8")
    slice_called = False
    conv_calls = 0

    def fail_convert(_path: str):
        nonlocal conv_calls
        conv_calls += 1
        return None, False

    def fake_slice(_ns):
        nonlocal slice_called
        slice_called = True
        return _sliced_3mf(tmp_path)

    svc = PipelineService(GoSteps(slice=fake_slice), convert_step=fail_convert)
    res = svc.prepare(
        _args(),
        source=str(step),
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path / "work"),
    )
    assert not res.ok
    assert "STEP" in (res.error or "")
    assert conv_calls == 1
    assert not slice_called


async def test_orient_while_loading_ignores_pose_keys_and_enter_preserves_pose(tmp_path, monkeypatch):
    """While load_pose_model is in flight, f is ignored and Enter cancels without wiping _start."""
    import asyncio
    import threading

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    load_started = threading.Event()
    allow_load = threading.Event()
    deps = _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path)))
    pipeline = deps.get_pipeline()
    real_load = pipeline.load_pose_model

    def blocking_load(path: str):
        load_started.set()
        allow_load.wait(timeout=5.0)
        return real_load(path)

    monkeypatch.setattr(pipeline, "load_pose_model", blocking_load)

    app = PlateApp(_args(), deps)
    try:
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)
            screen.query_one("#source-input", Input).value = stl
            screen.orientation = OrientRequest(face=2)
            screen._orientation_source = stl

            screen.action_orient()
            for _ in range(200):
                if load_started.is_set() and isinstance(app.screen, OrientScreen):
                    break
                await pilot.pause()
                await asyncio.sleep(0.01)
            assert load_started.is_set()
            orient = app.screen
            assert isinstance(orient, OrientScreen)
            assert orient.editor is None

            # Pose keys while loading do nothing (editor is None).
            await pilot.press("f")
            await pilot.pause()
            assert isinstance(app.screen, OrientScreen)

            # Pressing Enter while #orient-view is focused during loading cancels without wiping OrientRequest(face=2).
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, PrepareScreen)
            assert screen.orientation == OrientRequest(face=2)
            assert screen._orientation_source == stl

            allow_load.set()
            await _settle(pilot)
    finally:
        allow_load.set()


async def test_orient_enter_while_loading_preserves_prepared_result_and_failure_resets_none(tmp_path, monkeypatch):
    """Enter while loading preserves orientation and prepared result; Enter after load failure dismisses None."""
    import asyncio
    import threading

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    load_started = threading.Event()
    allow_load = threading.Event()
    deps = _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path)))
    pipeline = deps.get_pipeline()
    real_load = pipeline.load_pose_model

    def blocking_load(path: str):
        load_started.set()
        allow_load.wait(timeout=5.0)
        return real_load(path)

    monkeypatch.setattr(pipeline, "load_pose_model", blocking_load)

    app = PlateApp(_args(), deps)
    try:
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)
            screen.query_one("#source-input", Input).value = stl
            screen.orientation = OrientRequest(face=2)
            screen._orientation_source = stl
            screen.start_prepare()
            await _settle(pilot)
            prepared_result = screen.result
            assert prepared_result is not None

            screen.action_orient()
            for _ in range(200):
                if load_started.is_set() and isinstance(app.screen, OrientScreen):
                    break
                await pilot.pause()
                await asyncio.sleep(0.01)
            assert load_started.is_set()
            assert isinstance(app.screen, OrientScreen)

            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, PrepareScreen)
            assert screen.orientation == OrientRequest(face=2)
            assert screen.result is prepared_result

            allow_load.set()
            await _settle(pilot)

            # After an actual load failure, Enter on #orient-view still dismisses None (resets pose).
            bad = tmp_path / "broken_enter.stl"
            bad.write_text("solid x\nendsolid x\n", encoding="utf-8")
            dismissed: list[object] = []
            bad_orient = OrientScreen(deps, str(bad), OrientRequest(face=2))
            app.push_screen(bad_orient, dismissed.append)
            await _settle(pilot)
            assert bad_orient.editor is None
            assert bad_orient._load_failed is True
            bad_orient.query_one("#orient-view").focus()
            await pilot.pause()
            await pilot.press("enter")
            await _settle(pilot)
            assert dismissed == [None]
    finally:
        allow_load.set()


async def test_orient_cancel_during_load_and_action_use_after_load_failure(tmp_path, monkeypatch):
    """Escape during load drops late _loaded; action_use after load failure dismisses None."""
    import asyncio
    import threading

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    load_started = threading.Event()
    allow_load = threading.Event()
    deps = _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path)))
    pipeline = deps.get_pipeline()
    real_load = pipeline.load_pose_model

    def blocking_load(path: str):
        load_started.set()
        allow_load.wait(timeout=5.0)
        return real_load(path)

    monkeypatch.setattr(pipeline, "load_pose_model", blocking_load)

    app = PlateApp(_args(), deps)
    try:
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)
            screen.query_one("#source-input", Input).value = stl
            screen.orientation = OrientRequest(face=2)
            screen._orientation_source = stl

            screen.action_orient()
            for _ in range(200):
                if load_started.is_set() and isinstance(app.screen, OrientScreen):
                    break
                await pilot.pause()
                await asyncio.sleep(0.01)
            assert load_started.is_set()
            orient = app.screen
            assert isinstance(orient, OrientScreen)

            # Cancel while loading: OrientScreen leaves, and late _loaded sees _left=True and exits cleanly.
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, PrepareScreen)
            assert screen.orientation == OrientRequest(face=2)
            allow_load.set()
            await _settle(pilot)

            # Direct action_use after load failure must dismiss with None, never stale _start.
            bad = tmp_path / "broken.stl"
            bad.write_text("solid x\nendsolid x\n", encoding="utf-8")
            dismissed: list[object] = []
            bad_orient = OrientScreen(deps, str(bad), OrientRequest(face=3))
            app.push_screen(bad_orient, dismissed.append)
            await _settle(pilot)
            assert bad_orient.editor is None
            bad_orient.action_use()
            await _settle(pilot)
            assert dismissed == [None]
    finally:
        allow_load.set()


async def test_orient_unmount_guards_and_stale_worker_cancellations(tmp_path, monkeypatch):
    """_draw() unmount guard, stale plan/draw cancellation, _show guard, and call_from_thread RuntimeError."""
    import bambu_cli.tui.screens.orient as orient_screen_mod

    _install_ready_settings(tmp_path)
    stl = _stl(tmp_path)
    deps = _deps(GoSteps(download=Recorder(), slice=_slicer(tmp_path)))
    app = PlateApp(_args(), deps)

    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = stl
        await _orient(pilot, screen)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        assert orient.editor is not None

        # Stale _draw_worker before plan_orientation (ticket mismatch).
        plan_calls = 0
        orig_plan = orient_screen_mod.plan_orientation

        def spy_plan(*args, **kwargs):
            nonlocal plan_calls
            plan_calls += 1
            return orig_plan(*args, **kwargs)

        monkeypatch.setattr(orient_screen_mod, "plan_orientation", spy_plan)
        orient._draw_worker(orient._draws - 1, orient.editor.request, None, "iso", 10, 10, (0, 0, 0))
        assert plan_calls == 0

        # Stale _draw_worker after draw_model (ticket bumped mid-draw).
        cft_calls = 0
        orig_cft = app.call_from_thread

        def spy_cft(*args, **kwargs):
            nonlocal cft_calls
            cft_calls += 1
            return orig_cft(*args, **kwargs)

        def bumping_draw(*args, **kwargs):
            orient._draws += 1
            return orient_screen_mod.Text("x")

        monkeypatch.setattr(orient_screen_mod, "draw_model", bumping_draw)
        monkeypatch.setattr(app, "call_from_thread", spy_cft)
        orient._draw_worker(orient._draws, orient.editor.request, orient.editor.plan, "iso", 10, 10, (0, 0, 0))
        assert cft_calls == 0

        # Stale _show with mismatched ticket exits cleanly without querying widgets.
        orient._show(
            orient._draws - 1,
            orient.editor.request,
            orient.editor.plan,
            orient.editor.loaded.mesh,
            "iso",
            (10, 10),
            (0, 0, 0),
            orient_screen_mod.Text("stale"),
        )

        # Unmount RuntimeError containment in _load_worker and _draw_worker.
        monkeypatch.setattr(orient_screen_mod, "draw_model", lambda *_a, **_k: orient_screen_mod.Text("ok"))
        monkeypatch.setattr(app, "call_from_thread", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("gone")))
        orient._load_worker()
        orient._draw_worker(orient._draws, orient.editor.request, orient.editor.plan, "iso", 10, 10, (0, 0, 0))

        # Leave OrientScreen -> _left=True -> _draw(), on_resize(), and late _loaded() must be no-ops.
        monkeypatch.undo()
        await pilot.press("escape")
        await _settle(pilot)
        assert orient._left is True
        draws_before = orient._draws
        orient._draw()
        orient._loaded(None, None)
        from textual import events

        orient.on_resize(events.Resize(app.size, app.size))
        assert orient._draws == draws_before
