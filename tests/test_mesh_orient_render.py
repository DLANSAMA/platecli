from __future__ import annotations

import struct
import zlib

import pytest

from bambu_cli.mesh import (
    LoadedModel,
    MeshError,
    OrientRequest,
    load_model,
    orient,
    plan_orientation,
    write_oriented,
)
from bambu_cli.mesh.formats import load_stl, write_stl
from bambu_cli.mesh.geometry import IDENTITY, Mesh, matmul, rotation_about
from bambu_cli.mesh.orient import MAX_ROTATION_DEGREES, Analyzer, face_number_for, parse_rotation, placement
from bambu_cli.mesh.render import (
    BACKGROUND,
    MODEL,
    OVERHANG,
    VIEWS,
    Image,
    draw_text,
    render,
    text_width,
)
from bambu_cli.mesh.sheet import COLUMNS, TILE_W, render_sheet
from bambu_cli.mesh.threemf import load_3mf
from tests.mesh_shapes import box, flared_on_stem, pyramid_down, pyramid_up, thin_plate, write_3mf

# ---------------------------------------------------------------- orient


def test_inverted_pyramid_auto_lays_on_base():
    m = pyramid_down(20, 20)
    plan = plan_orientation(m, OrientRequest(mode="auto"))
    assert not plan.file_pose.stable
    assert plan.pose.stable
    assert plan.pose.height == pytest.approx(20)
    assert plan.pose.contact_area == pytest.approx(400, rel=0.02)
    assert plan.source == "auto" and plan.face == 1 and plan.changed
    placed = m.rotated(plan.rotation).translated(plan.translation)
    assert placed.bounds()[0][2] == pytest.approx(0, abs=1e-9)
    assert placed.size()[2] == pytest.approx(20)


def test_pyramid_up_keeps_file_pose():
    plan = plan_orientation(pyramid_up(), OrientRequest(mode="auto"))
    assert not plan.changed and plan.faces[0].stable


def test_thin_plate_face_one_lays_flat():
    plan = plan_orientation(thin_plate(), OrientRequest(face=1))
    assert plan.pose.height == pytest.approx(3)
    assert plan.source == "face"


def test_box_keeps_file_pose_as_face_one():
    m = box(20, 20, 20)
    plan = plan_orientation(m, OrientRequest(mode="auto"))
    assert not plan.changed
    assert plan.faces[0].rotation == IDENTITY
    assert plan.warning is None


def test_keep_mode_warns_on_inverted_pyramid():
    plan = plan_orientation(pyramid_down(), OrientRequest())
    assert plan.source == "file" and not plan.changed
    assert plan.warning and "auto would lay it on face 1" in plan.warning


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("x=90", ("x", 90.0)),
        ("Z:-45", ("z", -45.0)),
        ("y30", ("y", 30.0)),
        (" x = 10° ", ("x", 10.0)),
        ("z=5deg", ("z", 5.0)),
    ],
)
def test_parse_rotation_spellings(text, want):
    assert parse_rotation(text) == want


@pytest.mark.parametrize("text", ["", "w=90", "x=abc", "x=nan", "x=inf", f"x={MAX_ROTATION_DEGREES + 1}", "90"])
def test_parse_rotation_rejects(text):
    with pytest.raises(ValueError):
        parse_rotation(text)


def test_request_describe_changes_pose_extra_rotation():
    assert OrientRequest().describe() == "as exported"
    assert not OrientRequest().changes_pose
    assert OrientRequest(mode="auto").describe() == "auto"
    assert OrientRequest(face=3, rotations=(("z", 90.0),)).describe() == "face 3, z+90°"
    assert OrientRequest(mode="auto", face=2).describe() == "face 2"
    assert OrientRequest(rotations=(("x", 90.0),)).changes_pose
    assert not OrientRequest(rotations=(("x", 360.0),)).changes_pose
    # rotations apply in order: x then z
    r = OrientRequest(rotations=(("x", 90.0), ("z", 90.0))).extra_rotation()
    expect = orient.matmul(rotation_about("z", 90), rotation_about("x", 90))
    assert r == expect


def test_plan_errors_and_rotation_composition():
    m = thin_plate()
    with pytest.raises(ValueError, match="face 99 does not exist"):
        plan_orientation(m, OrientRequest(face=99))
    with pytest.raises(ValueError):
        plan_orientation(m, OrientRequest(face=0))
    an = Analyzer(m)
    base = plan_orientation(m, OrientRequest(face=1), an)
    plan = plan_orientation(m, OrientRequest(face=1, rotations=(("z", 90.0),)), an)
    expect = orient.clean_matrix(orient.matmul(rotation_about("z", 90), base.rotation))
    assert plan.rotation == expect
    assert plan.pose.height == pytest.approx(3)
    assert plan.pose.size[0] == pytest.approx(base.pose.size[1])


def test_rotation_only_request_and_face_number_for():
    m = pyramid_down()
    plan = plan_orientation(m, OrientRequest(rotations=(("x", 180.0),)))
    assert plan.source == "file"
    assert plan.pose.stable
    assert plan.face is not None
    assert face_number_for(plan.faces, plan.rotation) == plan.face
    assert face_number_for([], IDENTITY) is None


def test_placement_keeps_xy_centre_and_floors_z():
    m = box(10, 20, 30, origin=(100, -50, 7))
    rot = rotation_about("x", 90)
    t = placement(m, rot)
    placed = m.rotated(rot).translated(t)
    lo, hi = placed.bounds()
    assert lo[2] == pytest.approx(0, abs=1e-9)
    assert (lo[0] + hi[0]) / 2 == pytest.approx(105)
    assert (lo[1] + hi[1]) / 2 == pytest.approx(-40)


def test_pose_down_and_rank_limit():
    an = Analyzer(box())
    ranked = an.rank(3)
    assert len(ranked) <= 3
    assert ranked[0].down == pytest.approx((0, 0, -1))


def test_degenerate_normal_bins_and_hull_edges():
    assert orient._hull([(0, 0), (1, 1)]) == [(0, 0), (1, 1)]
    assert not orient._inside([(0, 0), (1, 1)], (0.5, 0.5))
    # opposite-facing triangles of equal area in one bin cancel to a zero normal
    m = Mesh.empty()
    for p in [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)]:
        m.xs.append(p[0]), m.ys.append(p[1]), m.zs.append(p[2])
    for t in [(0, 1, 2), (0, 1, 3), (0, 3, 2), (1, 2, 3)]:
        m.tris.extend(t)
    assert Analyzer(m).rank()


# ---------------------------------------------------------------- render


def _count(img: Image, color) -> int:
    px = img.pixels
    return sum(1 for i in range(0, len(px), 3) if _near(tuple(px[i : i + 3]), color))


def _near(p, color) -> bool:
    """Shaded pixel: same hue direction as the base colour, any brightness."""
    k = max(p) / max(max(color), 1)
    return k > 0 and all(abs(p[i] - color[i] * k) < 3 for i in range(3))


def test_render_box_has_model_pixels():
    img = render(box(), IDENTITY, 120, 90)
    assert (img.width, img.height) == (120, 90) and len(img.pixels) == 120 * 90 * 3
    assert _count(img, MODEL) > 200
    assert _count(img, OVERHANG) == 0
    assert img.get(0, 0) == BACKGROUND


def test_render_inverted_pyramid_tips_tinted():
    # Its slopes touch the bed only at the apex: they still need support.
    img = render(pyramid_down(40, 10), IDENTITY, 160, 120, view="front")
    assert _count(img, OVERHANG) > 50


def test_render_flared_part_shows_overhang_tint():
    # Down-facing slopes are back faces from above, so look from the side.
    img = render(flared_on_stem(), IDENTITY, 160, 120, view="front")
    assert _count(img, OVERHANG) > 50


@pytest.mark.parametrize("view", sorted(VIEWS))
def test_every_view_renders(view):
    img = render(thin_plate(), IDENTITY, 100, 80, view=view)
    assert _count(img, MODEL) > 0


def test_render_open_mesh_and_degenerate_sizes():
    open_mesh = Mesh.empty()
    for p in [(0, 0, 0), (10, 0, 0), (0, 10, 0)]:
        open_mesh.xs.append(p[0]), open_mesh.ys.append(p[1]), open_mesh.zs.append(p[2])
    open_mesh.tris.extend((0, 1, 2))
    img = render(open_mesh, IDENTITY, 80, 60, view="top")
    assert _count(img, MODEL) > 0
    assert render(box(), IDENTITY, 1, 1).pixels == bytearray(bytes(BACKGROUND))
    assert render(Mesh.empty(), IDENTITY, 10, 10).pixels == bytearray(bytes(BACKGROUND) * 100)


def test_render_tiny_and_huge_models_exercise_subpixel_and_wide_grid():
    assert render(box(0.01, 0.01, 0.01), IDENTITY, 40, 30).width == 40
    big = render(box(400, 400, 5), IDENTITY, 80, 60, view="top")
    assert _count(big, MODEL) > 0


def test_image_primitives():
    img = Image.blank(6, 4, (1, 2, 3))
    img.put(1, 1, (9, 9, 9))
    img.put(-1, 0, (5, 5, 5))
    img.put(6, 0, (5, 5, 5))
    assert img.get(1, 1) == (9, 9, 9)
    img.fill(-3, -3, 2, 2, (7, 7, 7))
    assert img.get(0, 0) == (7, 7, 7) and img.get(2, 0) == (1, 2, 3)
    other = Image.blank(3, 3, (50, 60, 70))
    img.blit(other, 4, 2)
    assert img.get(5, 3) == (50, 60, 70)
    img.blit(other, -1, -1)  # clipped on top/left
    img.blit(other, 10, 0)  # fully outside horizontally
    img.blit(other, 0, 99)  # fully outside vertically


def _chunks(data: bytes):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    while pos < len(data):
        (n,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + n]
        (crc,) = struct.unpack(">I", data[pos + 8 + n : pos + 12 + n])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF
        yield kind, body
        pos += 12 + n


def test_png_is_valid():
    img = render(box(), IDENTITY, 37, 21)
    chunks = list(_chunks(img.png()))
    assert [k for k, _ in chunks] == [b"IHDR", b"IDAT", b"IEND"]
    w, h, depth, ctype = struct.unpack(">IIBB", chunks[0][1][:10])
    assert (w, h, depth, ctype) == (37, 21, 8, 2)
    assert len(zlib.decompress(chunks[1][1])) == 21 * (1 + 3 * 37)


def test_draw_text_and_width():
    img = Image.blank(80, 20, (0, 0, 0))
    end = draw_text(img, 2, 2, "Ab 1?", (255, 255, 255), 2)
    assert end == 2 + text_width("Ab 1?", 2) == 2 + 5 * 6 * 2
    assert any(img.pixels)
    blank = Image.blank(20, 10, (0, 0, 0))
    draw_text(blank, 0, 0, "~", (255, 255, 255))  # unknown glyph renders as a space
    assert not any(blank.pixels)


# ---------------------------------------------------------------- sheet


def test_render_sheet_dimensions_and_faces():
    m = thin_plate()
    request = OrientRequest(mode="auto")
    plan = plan_orientation(m, request)
    sheet, shown = render_sheet(m, plan, request, "plate-" + "x" * 200 + ".stl")
    assert shown == len(plan.faces)
    assert sheet.width == COLUMNS * TILE_W
    assert sheet.height > 0 and len(sheet.pixels) == sheet.width * sheet.height * 3
    assert sheet.png()[:8] == b"\x89PNG\r\n\x1a\n"


def test_render_sheet_tipping_pose_label_path():
    m = pyramid_down()
    request = OrientRequest(face=2, rotations=(("z", 30.0),))
    plan = plan_orientation(m, request)
    sheet, shown = render_sheet(m, plan, request, "p.stl")
    assert shown == len(plan.faces)


def test_render_sheet_reuses_matching_pick_tile_and_renders_rotated_pick_separately(monkeypatch):
    import bambu_cli.mesh.sheet as sheet_mod

    m = thin_plate()
    calls: list[tuple[object, str]] = []
    orig_render = sheet_mod.render

    def counted_render(mesh, pose=IDENTITY, width=320, height=240, *, view="iso", **kwargs):
        calls.append((pose, view))
        return orig_render(mesh, pose, width, height, view=view, **kwargs)

    monkeypatch.setattr(sheet_mod, "render", counted_render)

    # PICK matches FACE 1 (mode="auto"): iso picture is rendered once and reused.
    auto_req = OrientRequest(mode="auto")
    auto_plan = plan_orientation(m, auto_req)
    sheet, shown = render_sheet(m, auto_plan, auto_req, "plate.stl")
    assert shown == len(auto_plan.faces)
    assert len(calls) == len(auto_plan.faces) + 1
    assert calls.count((auto_plan.pose.rotation, "iso")) == 1
    assert calls.count((auto_plan.pose.rotation, "front")) == 1
    assert _count(sheet, MODEL) > 0

    # Extra rotation changes PICK away from every ranked face: both tiles render.
    calls.clear()
    rot_req = OrientRequest(face=1, rotations=(("z", 30.0),))
    rot_plan = plan_orientation(m, rot_req)
    render_sheet(m, rot_plan, rot_req, "plate.stl")
    assert len(calls) == len(rot_plan.faces) + 2
    assert calls.count((rot_plan.pose.rotation, "iso")) == 1
    assert calls.count((rot_plan.faces[0].rotation, "iso")) == 1


# ---------------------------------------------------------------- __init__


def test_load_model_dispatch(tmp_path):
    stl = str(tmp_path / "b.STL")
    write_stl(stl, box())
    m = load_model(stl)
    assert m.kind == "stl" and m.object_count == 1 and m.project is None
    obj = tmp_path / "t.obj"
    obj.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    assert load_model(str(obj)).kind == "obj"
    t = write_3mf(tmp_path / "p.3mf", {"1": box()}, [("1", None)])
    p = load_model(t)
    assert p.kind == "3mf" and p.project is not None and p.object_count == 1
    with pytest.raises(MeshError, match="orients .stl, .obj and .3mf"):
        load_model(str(tmp_path / "x.step"))


def test_write_oriented_stl(tmp_path):
    src = str(tmp_path / "pyr.stl")
    write_stl(src, pyramid_down(20, 20))
    model = load_model(src)
    plan = plan_orientation(model.mesh, OrientRequest(mode="auto"))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = write_oriented(model, plan, str(out_dir))
    assert out == str(out_dir / "pyr.stl")
    back = load_stl(out)
    lo, _ = back.bounds()
    assert lo[2] == pytest.approx(0, abs=1e-4)
    assert back.size()[2] == pytest.approx(plan.pose.height, abs=1e-4)


def test_write_oriented_3mf_keeps_other_members(tmp_path):
    import zipfile

    unit = "inch"
    src = write_3mf(
        tmp_path / "pyr.3mf",
        {"1": pyramid_down(1.0, 1.0)},
        [("1", "1 0 0 0 1 0 0 0 1 2 3 4")],
        unit=unit,
    )
    model = load_model(src)
    plan = plan_orientation(model.mesh, OrientRequest(mode="auto"))
    assert plan.changed
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = write_oriented(model, plan, str(out_dir))
    assert out.endswith("pyr.3mf")
    back = load_3mf(out)
    lo, _ = back.mesh.bounds()
    assert lo[2] == pytest.approx(0, abs=1e-6)
    assert back.mesh.size()[2] == pytest.approx(plan.pose.height, abs=1e-6)
    with zipfile.ZipFile(src) as a, zipfile.ZipFile(out) as b:
        assert a.namelist() == b.namelist()
        for name in a.namelist():
            if name != "3D/3dmodel.model":
                assert a.read(name) == b.read(name)


def test_write_oriented_3mf_with_two_items_refused(tmp_path):
    src = write_3mf(tmp_path / "two.3mf", {"1": box()}, [("1", None), ("1", None)])
    model = load_model(src)
    plan = plan_orientation(model.mesh, OrientRequest())
    with pytest.raises(MeshError, match="exactly one"):
        write_oriented(model, plan, str(tmp_path))
    assert isinstance(model, LoadedModel)


def test_rank_is_computed_once_per_analyzer(monkeypatch):
    from bambu_cli.mesh.orient import Analyzer

    analyzer = Analyzer(thin_plate())
    first = analyzer.rank()
    monkeypatch.setattr(analyzer, "candidate_rotations", lambda: pytest.fail("ranked twice"))
    assert analyzer.rank() == first
    assert analyzer.rank(2) == first[:2]


def test_rank_growing_limit_materializes_newly_exposed_poses(monkeypatch):
    m = flared_on_stem()
    expected = Analyzer(m).rank(6)
    analyzer = Analyzer(m)
    small = analyzer.rank(2)
    assert small == expected[:2]
    monkeypatch.setattr(analyzer, "candidate_rotations", lambda: pytest.fail("ranked twice"))
    grown = analyzer.rank(6)
    assert grown == expected
    assert all(all(dim > 0.0 for dim in p.size) for p in grown)


def test_cold_plan_and_warm_tui_edits_avoid_redundant_projections(monkeypatch):
    from bambu_cli.tui.orient_model import LoadedPoseModel, PoseEditor

    m = flared_on_stem()
    proj_calls = 0
    readonly_calls = 0
    pose_calls = 0

    orig_proj = Mesh.projection
    orig_readonly = Mesh._project_readonly
    orig_pose = Analyzer.pose

    def counted_proj(self, d):
        nonlocal proj_calls
        proj_calls += 1
        return orig_proj(self, d)

    def counted_readonly(self, d):
        nonlocal readonly_calls
        readonly_calls += 1
        return orig_readonly(self, d)

    def counted_pose(self, r):
        nonlocal pose_calls
        pose_calls += 1
        return orig_pose(self, r)

    monkeypatch.setattr(Mesh, "projection", counted_proj)
    monkeypatch.setattr(Mesh, "_project_readonly", counted_readonly)
    monkeypatch.setattr(Analyzer, "pose", counted_pose)

    # Cold plan_orientation
    analyzer = Analyzer(m)
    plan = plan_orientation(m, OrientRequest(mode="auto"), analyzer)
    assert proj_calls == 0
    assert pose_calls <= 2
    assert readonly_calls <= len(analyzer.candidate_rotations()) + 2 * len(plan.faces)

    # Warm TUI edits via PoseEditor
    loaded = LoadedPoseModel(
        name="part.stl",
        model=LoadedModel(path="part.stl", kind="stl", mesh=m, project=None),
        analyzer=analyzer,
    )
    editor = PoseEditor(loaded, OrientRequest(mode="auto"))

    proj_calls = readonly_calls = pose_calls = 0
    editor.next_face()
    editor.auto()
    editor.reset()
    assert proj_calls == 0
    assert readonly_calls == 0

    # A brand-new non-axis-aligned turn computes once, then revisiting hits cache
    proj_calls = readonly_calls = pose_calls = 0
    editor.turn("z", 35.0)
    assert proj_calls == 0
    assert readonly_calls <= 3
    assert pose_calls <= 2

    proj_calls = readonly_calls = pose_calls = 0
    editor.reset()
    editor.turn("z", 35.0)
    assert proj_calls == 0
    assert readonly_calls == 0


def test_analyzer_placement_matches_standalone_for_cached_and_uncached(monkeypatch):
    m = flared_on_stem()
    analyzer = Analyzer(m)
    plan = plan_orientation(m, OrientRequest(mode="auto"), analyzer)
    assert plan.translation == pytest.approx(placement(m, plan.rotation))

    # Cached placement does zero projections
    monkeypatch.setattr(
        Mesh,
        "_project_readonly",
        lambda self, d: pytest.fail("cached placement should not project"),
    )
    assert analyzer.placement(plan.rotation) == pytest.approx(plan.translation)

    # Uncached rotation still matches standalone placement
    monkeypatch.undo()
    extra = rotation_about("y", 37.0)
    assert analyzer.placement(extra) == pytest.approx(placement(m, extra))


def test_orient_streaming_extrema_avoids_full_projection_lists_and_matches_reference(monkeypatch):
    # Tilt the mesh so both candidate scoring and pose materialization exercise
    # general non-axis rotation rows.
    m = flared_on_stem().rotated(rotation_about("x", 27.0)).rotated(rotation_about("y", 19.0))
    m.facets()

    orig_projection = Mesh.projection
    monkeypatch.setattr(
        Mesh,
        "_project_readonly",
        lambda self, d: pytest.fail("orientation should stream extrema instead of allocating projection lists"),
    )
    monkeypatch.setattr(
        Mesh,
        "projection",
        lambda self, d: pytest.fail("orientation should not call Mesh.projection"),
    )

    analyzer = Analyzer(m)
    plan = plan_orientation(m, OrientRequest(mode="auto"), analyzer)
    extra = orient.matmul(rotation_about("z", 33.0), rotation_about("x", 21.0))
    extra_pose = analyzer.pose(extra)
    extra_place = placement(m, extra)

    monkeypatch.undo()
    # Cross-check every materialized pose's height, size, and placement against
    # full-list projections.
    lo, hi = m.bounds()
    cx, cy = (lo[0] + hi[0]) / 2.0, (lo[1] + hi[1]) / 2.0
    for pose in [*plan.faces, plan.pose, extra_pose]:
        px = orig_projection(m, pose.rotation[0])
        py = orig_projection(m, pose.rotation[1])
        pz = orig_projection(m, pose.rotation[2])
        assert pose.height == pytest.approx(max(pz) - min(pz), abs=1e-12)
        assert pose.size == pytest.approx((max(px) - min(px), max(py) - min(py), max(pz) - min(pz)), abs=1e-12)
        expected_place = (cx - (min(px) + max(px)) / 2.0, cy - (min(py) + max(py)) / 2.0, -min(pz))
        assert analyzer.placement(pose.rotation) == pytest.approx(expected_place, abs=1e-12)
    px = orig_projection(m, extra[0])
    py = orig_projection(m, extra[1])
    pz = orig_projection(m, extra[2])
    assert extra_place == pytest.approx(
        (cx - (min(px) + max(px)) / 2.0, cy - (min(py) + max(py)) / 2.0, -min(pz)),
        abs=1e-12,
    )


def test_render_without_grid_draws_a_plain_bed():
    from bambu_cli.mesh.render import BED_GRID

    def exact(img: Image) -> int:
        # _count matches any brightness of a hue, and the bed shares the grid's.
        px = img.pixels
        return sum(1 for i in range(0, len(px), 3) if tuple(px[i : i + 3]) == BED_GRID)

    assert exact(render(box(), IDENTITY, 160, 120)) > 0
    assert exact(render(box(), IDENTITY, 160, 120, grid=False)) == 0


@pytest.mark.parametrize(
    ("turns", "said"),
    [
        ((), None),
        ((("x", 90.0),), "90° about X"),
        ((("x", -90.0),), "-90° about X"),
        ((("y", 180.0),), "180° about Y"),
        ((("y", -180.0),), "180° about Y"),
        ((("z", 45.0),), "45° about Z"),
        ((("z", 0.2),), None),
        ((("x", 90.0), ("z", 90.0)), "120°"),
    ],
)
def test_describe_turn(turns, said):
    from bambu_cli.mesh import describe_turn

    assert describe_turn(OrientRequest(rotations=turns).extra_rotation()) == said


def test_ansi_half_blocks_pairs_rows_and_resets():
    from bambu_cli.mesh.render import Image, ansi_half_blocks

    img = Image.blank(3, 3, (0, 0, 0))
    img.put(0, 0, (255, 0, 0))
    img.put(0, 1, (0, 0, 255))
    lines = ansi_half_blocks(img)
    assert len(lines) == 2  # an odd last row pairs with itself
    assert lines[0].startswith("\x1b[38;2;255;0;0;48;2;0;0;255m\u2580")
    assert lines[0].endswith("\x1b[0m") and lines[0].count("\u2580") == 3
    # One colour change per run, not per cell.
    assert lines[1].count("\x1b[38;2;") == 1


def test_a_slab_thinner_than_a_pixel_still_shows_edge_on():
    # A 60 x 40 x 3 mm plate seen from the front in a 29 x 14 picture is under a
    # pixel tall; it must still draw as a line, not vanish between pixel centres.
    from bambu_cli.mesh import IDENTITY
    from bambu_cli.mesh.render import BACKGROUND, BED, render

    img = render(box(60, 40, 3), IDENTITY, 29, 14, view="front", grid=False)
    drawn = [
        (x, y) for y in range(img.height) for x in range(img.width) if img.get(x, y) not in (BACKGROUND, BED)
    ]
    assert len(drawn) >= 15
    assert {y for _x, y in drawn} <= {6, 7}


def _reference_render(
    mesh: Mesh,
    pose=IDENTITY,
    width: int = 120,
    height: int = 90,
    *,
    view: str = "iso",
    background=BACKGROUND,
    margin: float = 0.08,
    grid: bool = True,
) -> Image:
    """Straightforward mathematical reference implementation of ``render``."""
    import math

    from bambu_cli.mesh.geometry import matmul
    from bambu_cli.mesh.orient import CONTACT_EPS_MM, OVERHANG_COS
    from bambu_cli.mesh.render import _LIGHT, BED, BED_GRID, _view_matrix

    img = Image.blank(width, height, background)
    if width < 2 or height < 2 or mesh.triangle_count == 0:
        return img
    view_m = _view_matrix(view)
    full = matmul(view_m, pose)
    xs, ys, zs = mesh.xs, mesh.ys, mesh.zs

    pz = mesh.projection(pose[2])
    zmin = min(pz)
    px = mesh.projection(pose[0])
    py = mesh.projection(pose[1])
    cx = (min(px) + max(px)) / 2.0
    cy = (min(py) + max(py)) / 2.0
    half = max(max(px) - min(px), max(py) - min(py)) * 0.62 + 1.0

    r0, r1, r2 = full
    v0, v1, v2 = view_m
    ox = v0[0] * cx + v0[1] * cy + v0[2] * zmin
    oy = v1[0] * cx + v1[1] * cy + v1[2] * zmin
    oz = v2[0] * cx + v2[1] * cy + v2[2] * zmin
    sx = [r0[0] * x + r0[1] * y + r0[2] * z - ox for x, y, z in zip(xs, ys, zs, strict=True)]
    sy = [r1[0] * x + r1[1] * y + r1[2] * z - oy for x, y, z in zip(xs, ys, zs, strict=True)]
    sz = [r2[0] * x + r2[1] * y + r2[2] * z - oz for x, y, z in zip(xs, ys, zs, strict=True)]

    bed = [(-half, -half, 0.0), (half, -half, 0.0), (half, half, 0.0), (-half, half, 0.0)]
    bed_s = [(v0[0] * a + v0[1] * b + v0[2] * c, v1[0] * a + v1[1] * b + v1[2] * c) for a, b, c in bed]
    min_x = min(min(sx), *(p[0] for p in bed_s))
    max_x = max(max(sx), *(p[0] for p in bed_s))
    min_y = min(min(sy), *(p[1] for p in bed_s))
    max_y = max(max(sy), *(p[1] for p in bed_s))
    span_x = max(max_x - min_x, 1e-6)
    span_y = max(max_y - min_y, 1e-6)
    scale = min(width * (1.0 - 2 * margin) / span_x, height * (1.0 - 2 * margin) / span_y)
    mid_x = (min_x + max_x) / 2.0
    mid_y = (min_y + max_y) / 2.0
    hw, hh = width / 2.0, height / 2.0

    def to_screen(x: float, y: float) -> tuple[float, float]:
        return hw + (x - mid_x) * scale, hh - (y - mid_y) * scale

    zbuf = [-math.inf] * (width * height)
    pixels = img.pixels

    def tri(p0, p1, p2, d0, d1, d2, color) -> None:
        x0, y0 = p0
        x1, y1 = p1
        x2, y2 = p2
        area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
        bx0 = max(0, int(min(x0, x1, x2)))
        bx1 = min(width - 1, int(max(x0, x1, x2)))
        by0 = max(0, int(min(y0, y1, y2)))
        by1 = min(height - 1, int(max(y0, y1, y2)))
        if bx1 < bx0 or by1 < by0:
            return
        cbytes = bytes(color)
        tx = max(x0, x1, x2) - min(x0, x1, x2)
        ty = max(y0, y1, y2) - min(y0, y1, y2)
        if abs(area) < 1.0 or (bx0 == bx1 and by0 == by1) or tx < 1.0 or ty < 1.0:
            depth = (d0 + d1 + d2) / 3.0
            if ty < 1.0 <= tx:
                row_y = int((min(y0, y1, y2) + max(y0, y1, y2)) / 2.0)
                cells = [(px_, row_y) for px_ in range(bx0, bx1 + 1)]
            elif tx < 1.0 <= ty:
                col_x = int((min(x0, x1, x2) + max(x0, x1, x2)) / 2.0)
                cells = [(col_x, py_) for py_ in range(by0, by1 + 1)]
            else:
                cells = [(int((x0 + x1 + x2) / 3.0), int((y0 + y1 + y2) / 3.0))]
            for px_, py_ in cells:
                if 0 <= px_ < width and 0 <= py_ < height:
                    idx = py_ * width + px_
                    if depth > zbuf[idx]:
                        zbuf[idx] = depth
                        pixels[3 * idx : 3 * idx + 3] = cbytes
            return
        inv = 1.0 / area
        for py_ in range(by0, by1 + 1):
            fy = py_ + 0.5
            row = py_ * width
            for px_ in range(bx0, bx1 + 1):
                fx = px_ + 0.5
                w0 = ((x1 - fx) * (y2 - fy) - (x2 - fx) * (y1 - fy)) * inv
                if w0 < 0:
                    continue
                w1 = ((x2 - fx) * (y0 - fy) - (x0 - fx) * (y2 - fy)) * inv
                if w1 < 0:
                    continue
                w2 = 1.0 - w0 - w1
                if w2 < 0:
                    continue
                depth = w0 * d0 + w1 * d1 + w2 * d2
                idx = row + px_
                if depth > zbuf[idx]:
                    zbuf[idx] = depth
                    pixels[3 * idx : 3 * idx + 3] = cbytes

    bed_depth = [v2[0] * a + v2[1] * b + v2[2] * c for a, b, c in bed]
    bed_px = [to_screen(*p) for p in bed_s]
    for i0, i1, i2 in ((0, 1, 2), (0, 2, 3)):
        tri(bed_px[i0], bed_px[i1], bed_px[i2], bed_depth[i0] - 1e6, bed_depth[i1] - 1e6, bed_depth[i2] - 1e6, BED)
    step = 10.0 if half < 150 else 50.0
    g = -math.floor(half / step) * step
    while grid and g <= half:
        for start, end in (((g, -half), (g, half)), ((-half, g), (half, g))):
            ax_, ay_ = to_screen(v0[0] * start[0] + v0[1] * start[1], v1[0] * start[0] + v1[1] * start[1])
            bx_, by_ = to_screen(v0[0] * end[0] + v0[1] * end[1], v1[0] * end[0] + v1[1] * end[1])
            n = int(max(abs(bx_ - ax_), abs(by_ - ay_))) + 1
            for k in range(n + 1):
                t = k / n
                gx = int(ax_ + (bx_ - ax_) * t)
                gy = int(ay_ + (by_ - ay_) * t)
                if 0 <= gx < width and 0 <= gy < height and zbuf[gy * width + gx] < -1e5:
                    o = 3 * (gy * width + gx)
                    pixels[o : o + 3] = bytes(BED_GRID)
        g += step

    facets = mesh.facets()
    nxs, nys, nzs = facets.nx, facets.ny, facets.nz
    pr = pose[2]
    lx, ly, lz = _LIGHT
    ll = math.sqrt(lx * lx + ly * ly + lz * lz)
    lx, ly, lz = lx / ll, ly / ll, lz / ll
    screen_x = [hw + (v - mid_x) * scale for v in sx]
    screen_y = [hh - (v - mid_y) * scale for v in sy]
    tris = mesh.tris
    cull = facets.closed
    for t in range(mesh.triangle_count):
        nx, ny, nz = nxs[t], nys[t], nzs[t]
        vz = r2[0] * nx + r2[1] * ny + r2[2] * nz
        if cull and vz <= 0.0:
            continue
        vx = r0[0] * nx + r0[1] * ny + r0[2] * nz
        vy = r1[0] * nx + r1[1] * ny + r1[2] * nz
        if vz < 0.0:
            vx, vy, vz = -vx, -vy, -vz
        up = pr[0] * nx + pr[1] * ny + pr[2] * nz
        i, j, k = tris[3 * t], tris[3 * t + 1], tris[3 * t + 2]
        base = MODEL
        if up < -OVERHANG_COS and max(pz[i], pz[j], pz[k]) - zmin > CONTACT_EPS_MM:
            base = OVERHANG
        lk = 0.32 + 0.68 * max(0.0, vx * lx + vy * ly + vz * lz)
        color = (min(255, int(base[0] * lk)), min(255, int(base[1] * lk)), min(255, int(base[2] * lk)))
        tri(
            (screen_x[i], screen_y[i]),
            (screen_x[j], screen_y[j]),
            (screen_x[k], screen_y[k]),
            sz[i],
            sz[j],
            sz[k],
            color,
        )
    return img


def _reference_ansi_half_blocks(image: Image) -> list[str]:
    lines = []
    for y in range(0, image.height, 2):
        lower_y = y + 1 if y + 1 < image.height else y
        parts: list[str] = []
        last = None
        for x in range(image.width):
            pair = (image.get(x, y), image.get(x, lower_y))
            if pair != last:
                (tr, tg, tb), (br, bg, bb) = pair
                parts.append(f"\x1b[38;2;{tr};{tg};{tb};48;2;{br};{bg};{bb}m")
                last = pair
            parts.append("\u2580")
        parts.append("\x1b[0m")
        lines.append("".join(parts))
    return lines


def test_render_and_ansi_equivalence_across_mesh_types():
    from bambu_cli.mesh.render import ansi_half_blocks

    open_mesh = Mesh.empty()
    for p in [(0, 0, 0), (10, 0, 0), (0, 10, 0), (10, 10, 5)]:
        open_mesh.xs.append(p[0])
        open_mesh.ys.append(p[1])
        open_mesh.zs.append(p[2])
    open_mesh.tris.extend((0, 1, 2, 1, 3, 2))

    tilted = matmul(rotation_about("z", 23), rotation_about("x", 37))
    rot_x90 = rotation_about("x", 90)
    rot_y_neg90 = rotation_about("y", -90)
    rot_z90 = rotation_about("z", 90)
    rot_y40 = rotation_about("y", 40)
    rot_z30 = rotation_about("z", 30)

    cases = [
        # closed meshes
        (box(), IDENTITY, 120, 90, "iso", True),
        (box(), IDENTITY, 120, 90, "front", False),
        (box(20, 30, 15, origin=(100, -50, 7)), rotation_about("x", 35), 100, 75, "iso", True),
        (thin_plate(), IDENTITY, 80, 60, "side", True),
        # tilted poses and 90-degree rotations across all four views
        (box(20, 30, 15, origin=(10, -5, 3)), tilted, 80, 60, "iso", True),
        (box(20, 30, 15, origin=(10, -5, 3)), tilted, 80, 60, "front", True),
        (box(20, 30, 15, origin=(10, -5, 3)), tilted, 80, 60, "side", False),
        (box(20, 30, 15, origin=(10, -5, 3)), tilted, 80, 60, "top", True),
        (box(20, 30, 15), rot_x90, 80, 60, "front", True),
        (box(20, 30, 15), rot_y_neg90, 80, 60, "side", True),
        (box(20, 30, 15), rot_z90, 80, 60, "top", True),
        (box(20, 30, 15), rot_y40, 80, 60, "iso", False),
        (box(20, 30, 15), rot_z30, 80, 60, "front", False),
        # open mesh (both front and back faces via two-sided shading) across views
        (open_mesh, IDENTITY, 60, 45, "top", True),
        (open_mesh, rotation_about("x", 180), 60, 45, "iso", True),
        (open_mesh, tilted, 60, 45, "front", True),
        (open_mesh, rot_x90, 61, 46, "side", False),
        # overhang meshes across views and poses
        (pyramid_down(40, 10), IDENTITY, 120, 90, "front", True),
        (pyramid_down(40, 10), tilted, 80, 60, "iso", True),
        (pyramid_down(40, 10), rot_x90, 80, 60, "side", True),
        (flared_on_stem(), IDENTITY, 120, 90, "front", True),
        (flared_on_stem(), tilted, 80, 60, "top", True),
        # sub-pixel meshes (horizontal line, vertical line, and dot fallbacks)
        (box(60, 40, 3), IDENTITY, 29, 14, "front", False),
        (box(3, 40, 60), IDENTITY, 29, 14, "front", False),
        (box(0.01, 0.01, 0.01), IDENTITY, 40, 31, "iso", True),
    ]
    for mesh, pose, w, h, view, grid in cases:
        got = render(mesh, pose, w, h, view=view, grid=grid)
        want = _reference_render(mesh, pose, w, h, view=view, grid=grid)
        assert got.pixels == want.pixels
        assert got.png() == want.png()
        assert ansi_half_blocks(got) == _reference_ansi_half_blocks(want)


def test_render_and_ansi_avoid_per_triangle_and_per_cell_call_amplification(monkeypatch):
    import sys

    from bambu_cli.mesh.render import ansi_half_blocks

    # Build a small mesh (12 tris) and a larger mesh (120 tris) with cached facets.
    small = box()
    small.facets()

    big = Mesh.empty()
    for step in range(10):
        piece = box(10, 10, 10, origin=(step * 12.0, 0.0, 0.0))
        off = big.vertex_count
        big.xs.extend(piece.xs)
        big.ys.extend(piece.ys)
        big.zs.extend(piece.zs)
        big.tris.extend(i + off for i in piece.tris)
    big.facets()

    def count_py_calls(fn) -> int:
        calls = 0

        def profiler(_frame, event, _arg):
            nonlocal calls
            if event == "call":
                calls += 1

        sys.setprofile(profiler)
        try:
            fn()
        finally:
            sys.setprofile(None)
        return calls

    small_calls = count_py_calls(lambda: render(small, IDENTITY, 60, 40, grid=False))
    big_calls = count_py_calls(lambda: render(big, IDENTITY, 60, 40, grid=False))
    assert big.triangle_count == 10 * small.triangle_count
    assert big_calls == small_calls

    tilted = matmul(rotation_about("z", 23), rotation_about("x", 37))
    small_tilted_calls = count_py_calls(lambda: render(small, tilted, 60, 40, grid=False))
    big_tilted_calls = count_py_calls(lambda: render(big, tilted, 60, 40, grid=False))
    assert big_tilted_calls == small_tilted_calls

    img = render(small, IDENTITY, 30, 19, grid=False)
    monkeypatch.setattr(Image, "get", lambda *_args, **_kwargs: pytest.fail("ansi_half_blocks must not call Image.get"))
    lines = ansi_half_blocks(img)
    assert len(lines) == 10


def test_pose_bounds_cache_reuse_invalidation_and_eviction(monkeypatch):
    from bambu_cli.mesh.geometry import _POSE_BOUNDS_CACHE_MAX

    # 1. Empty mesh raises MeshError.
    with pytest.raises(MeshError, match="no vertices"):
        Mesh.empty()._pose_bounds(IDENTITY)

    # 2. Cache reuse across iso and front views for the same pose.
    m = box(20, 30, 15, origin=(5, -10, 2))
    tilted = matmul(rotation_about("z", 23), rotation_about("x", 37))
    assert len(m._pose_bounds_cache) == 0

    img_iso = render(m, tilted, 60, 45, view="iso", grid=False)
    assert tilted in m._pose_bounds_cache
    cached_bounds = m._pose_bounds_cache[tilted]

    # Fail if _pose_bounds tries to recompute via bounds() on the second view.
    real_bounds = m.bounds
    bounds_calls = 0

    def counting_bounds():
        nonlocal bounds_calls
        bounds_calls += 1
        return real_bounds()

    monkeypatch.setattr(m, "bounds", counting_bounds)
    # _pose_bounds hits cache; render() calls m.bounds() once for view-frame unit-axis checks.
    img_front = render(m, tilted, 60, 45, view="front", grid=False)
    assert bounds_calls == 1
    assert m._pose_bounds(tilted) == cached_bounds
    assert bounds_calls == 1
    assert img_iso.pixels == _reference_render(m, tilted, 60, 45, view="iso", grid=False).pixels
    assert img_front.pixels == _reference_render(m, tilted, 60, 45, view="front", grid=False).pixels
    monkeypatch.setattr(m, "bounds", real_bounds)

    # 3. Cache invalidation after mutating mesh.xs (and corresponding ys/zs).
    m.xs.append(250.0)
    m.ys.append(0.0)
    m.zs.append(0.0)
    updated_bounds = m._pose_bounds(tilted)
    assert updated_bounds != cached_bounds
    assert len(m._pose_bounds_cache) == 1

    # 4. Bounded eviction after 32 poses (oldest entry evicted on 33rd pose).
    m2 = box(10, 20, 30)
    poses = [rotation_about("z", float(deg)) for deg in range(1, _POSE_BOUNDS_CACHE_MAX + 2)]
    for pose in poses[:_POSE_BOUNDS_CACHE_MAX]:
        m2._pose_bounds(pose)
    assert len(m2._pose_bounds_cache) == _POSE_BOUNDS_CACHE_MAX
    assert poses[0] in m2._pose_bounds_cache

    m2._pose_bounds(poses[_POSE_BOUNDS_CACHE_MAX])
    assert len(m2._pose_bounds_cache) == _POSE_BOUNDS_CACHE_MAX
    assert poses[0] not in m2._pose_bounds_cache
    assert poses[1] in m2._pose_bounds_cache
    assert poses[_POSE_BOUNDS_CACHE_MAX] in m2._pose_bounds_cache

    # 5. All unit-axis / non-axis branch combinations match direct dot-product bounds.
    branch_poses = [
        IDENTITY,
        rotation_about("x", 90),
        rotation_about("y", -90),
        rotation_about("z", 180),
        rotation_about("x", 35),
        rotation_about("y", 40),
        rotation_about("z", 25),
        tilted,
        # Synthetic single-non-axis-row matrices to cover the 3 single-row branches:
        ((0.6, 0.8, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        ((1.0, 0.0, 0.0), (0.6, 0.8, 0.0), (0.0, 0.0, 1.0)),
        ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.6, 0.0, 0.8)),
    ]
    m3 = box(12, 23, 34, origin=(-7, 4, -2))
    for pose in branch_poses:
        got = m3._pose_bounds(pose)
        px = m3.projection(pose[0])
        py = m3.projection(pose[1])
        pz = m3.projection(pose[2])
        want = (min(px), max(px), min(py), max(py), min(pz))
        assert got == pytest.approx(want, abs=1e-12)


def _uv_sphere(stacks: int = 24, slices: int = 24, radius: float = 15.0) -> Mesh:
    import math

    from tests.mesh_shapes import make_mesh

    verts: list[tuple[float, float, float]] = [(0.0, 0.0, radius)]
    for i in range(1, stacks):
        phi = math.pi * i / stacks
        sp, cp = math.sin(phi), math.cos(phi)
        for j in range(slices):
            theta = 2.0 * math.pi * j / slices
            verts.append((radius * sp * math.cos(theta), radius * sp * math.sin(theta), radius * cp))
    verts.append((0.0, 0.0, -radius))
    south = len(verts) - 1
    tris: list[tuple[int, int, int]] = []
    for j in range(slices):
        jn = (j + 1) % slices
        tris.append((0, 1 + j, 1 + jn))
    for i in range(stacks - 2):
        r0 = 1 + i * slices
        r1 = 1 + (i + 1) * slices
        for j in range(slices):
            jn = (j + 1) % slices
            tris.append((r0 + j, r1 + j, r1 + jn))
            tris.append((r0 + j, r1 + jn, r0 + jn))
    last_ring = 1 + (stacks - 2) * slices
    for j in range(slices):
        jn = (j + 1) % slices
        tris.append((last_ring + j, south, last_ring + jn))
    return make_mesh(verts, tris)


def _filleted_cylinder(
    radial_segs: int = 32,
    fillet_segs: int = 6,
    radius: float = 12.0,
    height: float = 20.0,
    fillet: float = 2.5,
) -> Mesh:
    import math

    from tests.mesh_shapes import make_mesh

    profile: list[tuple[float, float]] = []
    for k in range(fillet_segs + 1):
        ang = -math.pi / 2 + (math.pi / 2) * (k / fillet_segs)
        profile.append(((radius - fillet) + fillet * math.cos(ang), fillet + fillet * math.sin(ang)))
    for k in range(fillet_segs + 1):
        ang = (math.pi / 2) * (k / fillet_segs)
        profile.append(((radius - fillet) + fillet * math.cos(ang), (height - fillet) + fillet * math.sin(ang)))
    verts: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
    for r, z in profile:
        for j in range(radial_segs):
            theta = 2.0 * math.pi * j / radial_segs
            verts.append((r * math.cos(theta), r * math.sin(theta), z))
    verts.append((0.0, 0.0, height))
    top_center = len(verts) - 1
    tris: list[tuple[int, int, int]] = []
    for j in range(radial_segs):
        jn = (j + 1) % radial_segs
        tris.append((0, 1 + jn, 1 + j))
    for i in range(len(profile) - 1):
        r0 = 1 + i * radial_segs
        r1 = 1 + (i + 1) * radial_segs
        for j in range(radial_segs):
            jn = (j + 1) % radial_segs
            tris.append((r0 + j, r0 + jn, r1 + jn))
            tris.append((r0 + j, r1 + jn, r1 + j))
    last_ring = 1 + (len(profile) - 1) * radial_segs
    for j in range(radial_segs):
        jn = (j + 1) % radial_segs
        tris.append((top_center, last_ring + j, last_ring + jn))
    return make_mesh(verts, tris)


def _flat_scan_reference_score(analyzer: Analyzer, rotation):
    """Reference implementation matching the original flat normal-bin scan."""
    rotation = orient.clean_matrix(rotation)
    mesh, facets, bins = analyzer.mesh, analyzer.facets, analyzer.bins
    up = rotation[2]
    z = mesh._project_readonly(up)
    zmin, zmax = min(z), max(z)
    height = zmax - zmin
    ux, uy, uz = up

    overhang_total = 0.0
    contact = 0.0
    contact_raw = 0.0
    contact_vertices: set[int] = set()
    limit = zmin + orient.CONTACT_EPS_MM
    tris = mesh.tris
    nxs, nys, nzs, areas = facets.nx, facets.ny, facets.nz, facets.area
    down_bin_cos = orient.DOWN_COS - 0.05
    for normal, area, members in zip(bins.normal, bins.area, bins.members, strict=True):
        facing = ux * normal[0] + uy * normal[1] + uz * normal[2]
        if facing < -orient.OVERHANG_COS:
            overhang_total += area
        if facing >= -down_bin_cos:
            continue
        for t in members:
            nzp = ux * nxs[t] + uy * nys[t] + uz * nzs[t]
            if nzp >= -orient.DOWN_COS:
                continue
            i, j, k = tris[3 * t], tris[3 * t + 1], tris[3 * t + 2]
            if z[i] <= limit and z[j] <= limit and z[k] <= limit:
                contact += areas[t] * -nzp
                contact_raw += areas[t]
                contact_vertices.update((i, j, k))
    overhang = max(0.0, overhang_total - contact_raw)

    stable = False
    if contact >= orient.MIN_CONTACT_MM2:
        r00, r01, r02 = rotation[0]
        r10, r11, r12 = rotation[1]
        xs, ys, zs = mesh.xs, mesh.ys, mesh.zs
        hull = orient._hull(
            [
                (
                    r00 * xs[i] + r01 * ys[i] + r02 * zs[i],
                    r10 * xs[i] + r11 * ys[i] + r12 * zs[i],
                )
                for i in contact_vertices
            ]
        )
        com = orient.apply(rotation, facets.centroid)
        stable = orient._inside(hull, (com[0], com[1]), margin=1e-6 * analyzer.diag * analyzer.diag)

    total = facets.total_area
    score = (
        overhang / total
        + 0.15 * height / analyzer.diag
        - 0.5 * min(contact / total, 0.25)
        + (0.0 if stable else orient._UNSTABLE_PENALTY)
        - (orient._FILE_POSE_BONUS if orient.is_identity(rotation) else 0.0)
    )
    return orient._ScoredPose(rotation, height, contact, overhang, stable, score, zmin)


def test_coarse_hierarchy_and_height_filter_match_flat_reference():
    # Asymmetric box, curved UV sphere (symmetric), asymmetric ellipsoid-like sphere,
    # filleted cylinder, and a mesh with an injected degenerate zero-normal bin.
    degen = box(10.0, 12.0, 14.0)
    asym_sphere = _uv_sphere(stacks=20, slices=20, radius=15.0)
    for idx in range(len(asym_sphere.xs)):
        asym_sphere.xs[idx] *= 1.15
        asym_sphere.ys[idx] *= 0.92

    cases = [
        ("box", box(20.0, 15.0, 10.0)),
        ("uv_sphere", _uv_sphere(stacks=24, slices=24, radius=15.0)),
        ("asym_sphere", asym_sphere),
        ("filleted_cylinder", _filleted_cylinder(radial_segs=32, fillet_segs=6)),
        ("degenerate_bin", degen),
    ]
    extra_rotations = [
        IDENTITY,
        rotation_about("x", 37.0),
        orient.matmul(rotation_about("y", 63.0), rotation_about("x", 125.0)),
    ]

    for name, mesh in cases:
        an = Analyzer(mesh)
        if name == "degenerate_bin":
            # Inject a degenerate zero-normal bin to exercise Requirement 5 directly.
            an.bins.keys.append((0, 0, 0))
            an.bins.area.append(5.0)
            an.bins.normal.append((0.0, 0.0, 0.0))
            an.bins.members.append([0])
            an._coarse_cells = orient._build_coarse_cells(an.bins)

        # Verify every candidate rotation matches flat-scan reference via Analyzer.pose()
        cands = an.candidate_rotations()
        for r in cands:
            got_pose = an.pose(r)
            want_pose = _flat_scan_reference_score(an, r)
            assert got_pose.rotation == want_pose.rotation
            assert got_pose.stable == want_pose.stable
            assert got_pose.height == pytest.approx(want_pose.height, abs=1e-9)
            assert got_pose.contact_area == pytest.approx(want_pose.contact_area, abs=1e-9)
            assert got_pose.overhang_area == pytest.approx(want_pose.overhang_area, abs=1e-9)
            assert got_pose.score == pytest.approx(want_pose.score, abs=1e-9)
            assert got_pose.size == pytest.approx(an._materialize(want_pose).size, abs=1e-9)

        # Verify rank() matches flat-scan reference.
        # Only assert exact rotation/size order for poses strictly separated in
        # score from adjacent candidates: symmetric meshes (e.g. filleted
        # cylinder side poses, ellipsoid reflections) have mathematically tied
        # candidates where 1-ULP summation-order differences can swap ties
        # across platforms/libm implementations.
        got_ranked = an.rank()
        want_scored = [_flat_scan_reference_score(an, r) for r in cands]
        want_scored.sort(key=lambda p: p.score)
        want_ranked = [an._materialize(p) for p in want_scored[: orient.MAX_FACES]]
        assert len(got_ranked) == len(want_ranked)
        for idx, (got, want) in enumerate(zip(got_ranked, want_ranked, strict=True)):
            prev_gap = abs(want_scored[idx].score - want_scored[idx - 1].score) if idx > 0 else float("inf")
            next_gap = (
                abs(want_scored[idx + 1].score - want_scored[idx].score)
                if idx + 1 < len(want_scored)
                else float("inf")
            )
            if min(prev_gap, next_gap) > 1e-9:
                assert got.rotation == want.rotation
                assert got.size == pytest.approx(want.size, abs=1e-9)
            assert got.stable == want.stable
            assert got.height == pytest.approx(want.height, abs=1e-9)
            assert got.contact_area == pytest.approx(want.contact_area, abs=1e-9)
            assert got.overhang_area == pytest.approx(want.overhang_area, abs=1e-9)
            assert got.score == pytest.approx(want.score, abs=1e-9)

        # Verify single-pose Analyzer.pose() calls match flat-scan reference
        for rot in extra_rotations:
            got_pose = an.pose(rot)
            want_pose = _flat_scan_reference_score(an, rot)
            assert got_pose.rotation == want_pose.rotation
            assert got_pose.stable == want_pose.stable
            assert got_pose.height == pytest.approx(want_pose.height, abs=1e-9)
            assert got_pose.contact_area == pytest.approx(want_pose.contact_area, abs=1e-9)
            assert got_pose.overhang_area == pytest.approx(want_pose.overhang_area, abs=1e-9)
            assert got_pose.score == pytest.approx(want_pose.score, abs=1e-9)


def test_coarse_pruning_and_height_first_contact_filter():
    # 1. Verify coarse-cell pruning skips the majority of fine bins on a curved UV sphere.
    sphere = _uv_sphere(stacks=24, slices=24, radius=15.0)
    an = Analyzer(sphere)
    scanned_fine_bins = 0

    class _CountingFineBins:
        def __init__(self, items):
            self._items = items

        def __iter__(self):
            nonlocal scanned_fine_bins
            scanned_fine_bins += len(self._items)
            return iter(self._items)

    an._coarse_cells = [
        (cx, cy, cz, cos_r, sin_r, cell_area, _CountingFineBins(fine_bins))  # type: ignore[misc]
        for cx, cy, cz, cos_r, sin_r, cell_area, fine_bins in an._coarse_cells
    ]
    total_non_zero_bins = sum(1 for n in an.bins.normal if n != (0.0, 0.0, 0.0))
    cand_count = len(an.candidate_rotations())
    an.rank()
    total_possible = total_non_zero_bins * cand_count
    assert total_possible > 0
    assert scanned_fine_bins < total_possible * 0.35

    # 2. Verify height-first filtering avoids reading triangle normals for triangles above zmin + CONTACT_EPS_MM.
    stacked = box(10.0, 10.0, 10.0, origin=(0.0, 0.0, 0.0))
    upper = box(10.0, 10.0, 10.0, origin=(0.0, 0.0, 20.0))
    off = stacked.vertex_count
    stacked.xs.extend(upper.xs)
    stacked.ys.extend(upper.ys)
    stacked.zs.extend(upper.zs)
    stacked.tris.extend(i + off for i in upper.tris)

    an_stacked = Analyzer(stacked)
    read_indices: set[int] = set()

    class _TrackingArray:
        def __init__(self, raw):
            self._raw = raw

        def __getitem__(self, idx: int) -> float:
            read_indices.add(idx)
            return self._raw[idx]

    an_stacked.facets.nx = _TrackingArray(an_stacked.facets.nx)  # type: ignore[assignment]
    an_stacked.facets.ny = _TrackingArray(an_stacked.facets.ny)  # type: ignore[assignment]
    an_stacked.facets.nz = _TrackingArray(an_stacked.facets.nz)  # type: ignore[assignment]

    pose = an_stacked.pose(IDENTITY)
    assert pose.contact_area == pytest.approx(100.0, abs=1e-9)
    # Lower box has triangles 0..11; upper floating box has triangles 12..23 (all at z >= 20 > CONTACT_EPS_MM).
    assert read_indices, "expected bottom-face triangles on the bed to have their normals read"
    assert all(t < 12 for t in read_indices), f"unexpected normal reads for floating triangles: {read_indices}"


# ---------------------------------------------------------------- bounded grid & non-finite guards


@pytest.mark.security
@pytest.mark.parametrize("span", [1e8, 1e20])
def test_render_extreme_coordinates_finishes_with_bounded_grid(span):
    from tests.mesh_shapes import make_mesh

    m = make_mesh([(0.0, 0.0, 0.0), (span, 0.0, 0.0), (0.0, span, 0.0)], [(0, 1, 2)])
    img = render(m, IDENTITY, 120, 90, view="iso", grid=True)
    assert img.png()[:8] == b"\x89PNG\r\n\x1a\n"
    assert _count(img, MODEL) > 0


def test_render_preserves_10mm_and_50mm_grid_for_normal_models():
    for m in (box(20, 20, 20), box(400, 400, 20), box(900, 900, 20)):
        got = render(m, IDENTITY, 120, 90, view="iso", grid=True)
        want = _reference_render(m, IDENTITY, 120, 90, view="iso", grid=True)
        assert got.pixels == want.pixels


@pytest.mark.security
@pytest.mark.parametrize(
    "verts",
    [
        [(-1e308, 0.0, 0.0), (1e308, 0.0, 0.0), (0.0, 1e308, 0.0)],
        [(0.0, 0.0, 0.0), (float("nan"), 0.0, 0.0), (0.0, 10.0, 0.0)],
        [(0.0, 0.0, 0.0), (float("inf"), 0.0, 0.0), (0.0, 10.0, 0.0)],
        [(0.0, 0.0, 0.0), (float("-inf"), 0.0, 0.0), (0.0, 10.0, 0.0)],
    ],
)
def test_render_nonfinite_and_overflowing_in_memory_meshes_return_blank(verts):
    from tests.mesh_shapes import make_mesh

    m = make_mesh(verts, [(0, 1, 2)])
    img = render(m, IDENTITY, 60, 40, view="iso", grid=True)
    assert img.pixels == Image.blank(60, 40, BACKGROUND).pixels


@pytest.mark.security
@pytest.mark.parametrize(
    ("kind", "coord"),
    [
        ("ascii_stl", 1e20),
        ("ascii_stl", 1e8),
        ("binary_stl", 1e20),
        ("obj", 1e20),
        ("obj", 1e8),
        ("3mf", 1e20),
        ("3mf", 1e8),
    ],
)
def test_preview_extreme_coordinates_across_formats(tmp_path, kind, coord):
    import argparse

    from bambu_cli.commands.orient import cmd_preview
    from tests.mesh_shapes import make_mesh

    if kind == "ascii_stl":
        src = tmp_path / f"extreme_{coord:.0e}.stl"
        src.write_text(
            f"solid tiny\n"
            f"  facet normal 0 0 1\n"
            f"    outer loop\n"
            f"      vertex 0 0 0\n"
            f"      vertex {coord} 0 0\n"
            f"      vertex 0 {coord} 0\n"
            f"    endloop\n"
            f"  endfacet\n"
            f"endsolid tiny\n"
        )
    elif kind == "binary_stl":
        src = tmp_path / f"extreme_{coord:.0e}_bin.stl"
        rec = struct.pack("<12fH", 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, coord, 0.0, 0.0, 0.0, coord, 0.0, 0)
        src.write_bytes(b"\0" * 80 + struct.pack("<I", 1) + rec)
    elif kind == "obj":
        src = tmp_path / f"extreme_{coord:.0e}.obj"
        src.write_text(f"v 0 0 0\nv {coord} 0 0\nv 0 {coord} 0\nf 1 2 3\n")
    else:
        m = make_mesh([(0.0, 0.0, 0.0), (coord, 0.0, 0.0), (0.0, coord, 0.0)], [(0, 1, 2)])
        src = tmp_path / f"extreme_{coord:.0e}.3mf"
        write_3mf(src, {"1": m}, [("1", None)])

    out = tmp_path / f"out_{kind}_{coord:.0e}.png"
    args = argparse.Namespace(file=str(src), json=False, orient=None, face=None, rotate=None, output=str(out))
    result = cmd_preview(args)
    assert result == str(out)
    assert out.is_file()
    assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.security
@pytest.mark.parametrize("bad_str", ["nan", "inf", "-inf", "1e500"])
def test_text_loaders_reject_nonfinite_coordinates(tmp_path, bad_str):
    from bambu_cli.mesh.formats import load_obj

    stl = tmp_path / "bad.stl"
    stl.write_text(
        f"solid x\n  facet normal 0 0 1\n    outer loop\n"
        f"      vertex 0 0 0\n      vertex {bad_str} 0 0\n      vertex 0 1 0\n"
        f"    endloop\n  endfacet\nendsolid x\n"
    )
    with pytest.raises(MeshError, match="non-finite"):
        load_stl(str(stl))

    obj = tmp_path / "bad.obj"
    obj.write_text(f"v 0 0 0\nv {bad_str} 0 0\nv 0 1 0\nf 1 2 3\n")
    with pytest.raises(MeshError, match="non-finite"):
        load_obj(str(obj))

    xml_vert = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        f'<object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/><vertex x="{bad_str}" y="0" z="0"/>'
        '<vertex x="0" y="1" z="0"/></vertices><triangles><triangle v1="0" v2="1" v3="2"/>'
        '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>'
    )
    p_vert = write_3mf(tmp_path / "bad_v.3mf", {}, [], xml=xml_vert)
    with pytest.raises(MeshError, match="Non-finite"):
        load_3mf(p_vert)

    xml_xf = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        '<object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/>'
        '<vertex x="0" y="1" z="0"/></vertices><triangles><triangle v1="0" v2="1" v3="2"/>'
        f'</triangles></mesh></object></resources><build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 {bad_str} 0 0"/>'
        "</build></model>"
    )
    p_xf = write_3mf(tmp_path / "bad_xf.3mf", {}, [], xml=xml_xf)
    with pytest.raises(MeshError, match="Non-finite"):
        load_3mf(p_xf)


@pytest.mark.security
@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("slot", [0, 1, 2])
def test_binary_stl_rejects_nonfinite_coordinates(tmp_path, bad_val, slot):
    verts = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    verts[slot][0] = bad_val
    rec = struct.pack("<12fH", 0.0, 0.0, 1.0, *verts[0], *verts[1], *verts[2], 0)
    path = tmp_path / "bad_bin.stl"
    path.write_bytes(b"\0" * 80 + struct.pack("<I", 1) + rec)
    with pytest.raises(MeshError, match="non-finite"):
        load_stl(str(path))


def _brute_extents(mesh: Mesh, d: tuple[float, float, float]) -> tuple[float, float]:
    verts = mesh._vertex_tuples()
    a, b, c = d
    x0, y0, z0 = verts[0]
    lo = hi = a * x0 + b * y0 + c * z0
    for x, y, z in verts:
        v = a * x + b * y + c * z
        if v < lo:
            lo = v
        elif v > hi:
            hi = v
    return lo, hi


def _subdivide_mesh(mesh: Mesh, copies_x: int, copies_y: int, dx: float, dy: float) -> Mesh:
    """Tile a mesh on a grid to exceed the spatial-cell vertex threshold."""
    from array import array

    xs = array("d")
    ys = array("d")
    zs = array("d")
    tris = array("l")
    for ix in range(copies_x):
        ox = ix * dx
        for iy in range(copies_y):
            oy = iy * dy
            off = len(xs)
            xs.extend(x + ox for x in mesh.xs)
            ys.extend(y + oy for y in mesh.ys)
            zs.extend(mesh.zs)
            tris.extend(i + off for i in mesh.tris)
    return Mesh(xs, ys, zs, tris)


def _open_hemisphere(stacks: int, slices: int, radius: float = 20.0) -> Mesh:
    import math
    from array import array

    xs = array("d", [0.0])
    ys = array("d", [0.0])
    zs = array("d", [radius])
    tris = array("l")
    for i in range(1, stacks + 1):
        phi = (math.pi * 0.5) * i / stacks
        sp, cp = math.sin(phi), math.cos(phi)
        for j in range(slices):
            theta = 2.0 * math.pi * j / slices
            xs.append(radius * sp * math.cos(theta))
            ys.append(radius * sp * math.sin(theta))
            zs.append(radius * cp)
    for j in range(slices):
        tris.extend((0, 1 + j, 1 + (j + 1) % slices))
    for i in range(stacks - 1):
        r0 = 1 + i * slices
        r1 = 1 + (i + 1) * slices
        for j in range(slices):
            jn = (j + 1) % slices
            tris.extend((r0 + j, r1 + j, r1 + jn, r0 + j, r1 + jn, r0 + jn))
    return Mesh(xs, ys, zs, tris)


def test_spatial_extent_pruning_bit_for_bit_identical_to_linear_scan():
    from array import array

    from bambu_cli.mesh.geometry import normalize

    # Degenerate zero-thickness flat plate (0-span Z, >= 512 vertices)
    n_grid = 25  # 625 vertices
    flat_xs = array("d", (float(i) * 1.3 - 15.0 for i in range(n_grid) for _ in range(n_grid)))
    flat_ys = array("d", (float(j) * 0.9 - 10.0 for _ in range(n_grid) for j in range(n_grid)))
    flat_zs = array("d", (4.25 for _ in range(n_grid * n_grid)))
    flat_plate = Mesh(flat_xs, flat_ys, flat_zs, array("l", [0, 1, 2]))

    # Collinear vertices (0-span X and Y, >= 512 vertices)
    collinear = Mesh(
        array("d", (2.5 for _ in range(600))),
        array("d", (-3.0 for _ in range(600))),
        array("d", (float(i) * 0.1 - 30.0 for i in range(600))),
        array("l", [0, 1, 2]),
    )

    # Single-point degenerate mesh (0-span X, Y, and Z, >= 512 vertices)
    point_cloud = Mesh(
        array("d", (1.25 for _ in range(600))),
        array("d", (-2.5 for _ in range(600))),
        array("d", (3.75 for _ in range(600))),
        array("l", [0, 1, 2]),
    )

    # Dense concave rotated part
    dense_concave = (
        _subdivide_mesh(flared_on_stem(), 6, 6, 35.0, 35.0)
        .rotated(rotation_about("x", 27.0))
        .rotated(rotation_about("y", 19.0))
        .rotated(rotation_about("z", 41.0))
    )

    meshes = [
        _uv_sphere(stacks=32, slices=32, radius=1.0),
        _subdivide_mesh(box(10.0, 20.0, 15.0), 8, 8, 12.0, 22.0),
        _subdivide_mesh(thin_plate(), 8, 8, 45.0, 45.0),
        box(20.0, 15.0, 10.0),  # below threshold
        thin_plate(),  # below threshold
        flat_plate,
        collinear,
        point_cloud,
        _open_hemisphere(stacks=24, slices=32, radius=20.0),
        dense_concave,
    ]

    # Directions covering all 8 sign octants plus axis-adjacent angles
    raw_dirs = [
        (0.37, 0.59, 0.71),
        (-0.37, 0.59, 0.71),
        (0.37, -0.59, 0.71),
        (0.37, 0.59, -0.71),
        (-0.37, -0.59, 0.71),
        (-0.37, 0.59, -0.71),
        (0.37, -0.59, -0.71),
        (-0.37, -0.59, -0.71),
        (0.999, -0.03, 0.03),
        (0.0, 0.6, -0.8),
    ]
    dirs = [normalize(d) for d in raw_dirs]

    for mesh in meshes:
        for d in dirs:
            assert mesh._project_extents(d) == _brute_extents(mesh, d)
        for i in range(0, len(dirs), 2):
            d0, d1 = dirs[i], dirs[i + 1]
            assert mesh._project_extents_pair(d0, d1) == (*_brute_extents(mesh, d0), *_brute_extents(mesh, d1))


def test_spatial_extent_pruning_inspects_small_fraction_of_vertices():
    from bambu_cli.mesh.geometry import normalize

    sphere = _uv_sphere(stacks=48, slices=48, radius=25.0)
    cells = sphere._get_spatial_cells()
    assert cells is not None

    inspected = 0

    class _CountingVerts(list):
        def __iter__(self):
            nonlocal inspected
            inspected += len(self)
            return super().__iter__()

    sphere._spatial_cells = tuple((aabb, _CountingVerts(cv)) for aabb, cv in cells)

    dirs = [
        normalize((0.37, 0.59, 0.71)),
        normalize((-0.61, 0.42, -0.67)),
        normalize((0.81, -0.51, 0.29)),
        normalize((-0.23, -0.74, 0.63)),
    ]
    for d in dirs:
        assert sphere._project_extents(d) == _brute_extents(sphere, d)

    avg_fraction = inspected / (len(dirs) * sphere.vertex_count)
    assert avg_fraction < 0.25, f"expected cell pruning to scan <25% of vertices, scanned {avg_fraction:.1%}"

    # Verify _project_extents_pair also uses cell pruning and scans a small fraction.
    inspected = 0
    assert sphere._project_extents_pair(dirs[0], dirs[1]) == (
        *_brute_extents(sphere, dirs[0]),
        *_brute_extents(sphere, dirs[1]),
    )
    pair_fraction = inspected / (2 * sphere.vertex_count)
    assert pair_fraction < 0.25, f"expected pair pruning to scan <25% of vertices, scanned {pair_fraction:.1%}"


def test_spatial_cells_threshold_invalidation_and_empty_error():
    empty = Mesh.empty()
    with pytest.raises(MeshError):
        empty._project_extents((0.5, 0.5, 0.7))
    with pytest.raises(MeshError):
        empty._project_extents_pair((0.5, 0.5, 0.7), (-0.5, 0.5, 0.7))

    # Small mesh below threshold never builds spatial cells.
    small = box(10.0, 20.0, 30.0)
    assert small._project_extents((0.6, 0.8, 0.0)) == _brute_extents(small, (0.6, 0.8, 0.0))
    assert small._spatial_cells is None

    # Dense mesh builds spatial cells lazily and invalidates when vertex lengths change.
    sphere = _uv_sphere(stacks=24, slices=24, radius=10.0)
    assert sphere._spatial_cells is None
    d = (0.6, 0.8, 0.0)
    lo0, hi0 = sphere._project_extents(d)
    cells_before = sphere._spatial_cells
    assert cells_before is not None
    # Second call reuses the cached spatial index.
    assert sphere._project_extents(d) == (lo0, hi0)
    assert sphere._spatial_cells is cells_before

    # Appending an extremal vertex invalidates and rebuilds the spatial index.
    sphere.xs.append(100.0)
    sphere.ys.append(100.0)
    sphere.zs.append(0.0)
    lo1, hi1 = sphere._project_extents(d)
    assert sphere._spatial_cells is not None
    assert sphere._spatial_cells is not cells_before
    assert (lo1, hi1) == _brute_extents(sphere, d)
    assert hi1 > hi0

    # Truncating below threshold clears cached spatial cells and falls back to linear scan.
    del sphere.xs[10:]
    del sphere.ys[10:]
    del sphere.zs[10:]
    assert sphere._project_extents(d) == _brute_extents(sphere, d)
    assert sphere._spatial_cells is None


# ---------------------------------------------------------------- render edge cases


def test_rasterize_tri_clipping_subpixel_and_zbuffer():
    import math

    from bambu_cli.mesh.render import _rasterize_tri

    w, h = 12, 10
    img = Image.blank(w, h, (0, 0, 0))
    zbuf = [-math.inf] * (w * h)
    px = img.pixels

    # Triangle with vertex 2 having smallest x and largest y, already y-sorted (y0 < y1 < y2),
    # exercising x2 < min_tx, y2 > max_ty, and no y2 < y1 swap.
    _rasterize_tri(4.0, 2.0, 8.0, 4.0, 2.0, 7.0, 5.0, 5.0, 5.0, 10, 20, 30, w, h, zbuf, px)
    assert img.get(4, 4) == (10, 20, 30)

    # Occluded triangle behind the first (depth 1.0 < 5.0) must not overwrite.
    _rasterize_tri(4.0, 2.0, 8.0, 4.0, 2.0, 7.0, 1.0, 1.0, 1.0, 99, 99, 99, w, h, zbuf, px)
    assert img.get(4, 4) == (10, 20, 30)

    # Completely off-screen triangles (left, right, top, bottom).
    for tri in (
        (-10.0, 1.0, -2.0, 5.0, -5.0, 8.0),
        (13.0, 1.0, 20.0, 5.0, 15.0, 8.0),
        (1.0, -10.0, 5.0, -2.0, 8.0, -5.0),
        (1.0, 11.0, 5.0, 15.0, 8.0, 20.0),
    ):
        _rasterize_tri(*tri, 10.0, 10.0, 10.0, 200, 1, 1, w, h, zbuf, px)

    # Large diamond spanning outside all four viewport edges clips both top and bottom halves.
    _rasterize_tri(6.0, -4.0, 16.0, 5.0, 6.0, 14.0, 2.0, 2.0, 2.0, 11, 22, 33, w, h, zbuf, px)
    _rasterize_tri(6.0, -4.0, -4.0, 5.0, 6.0, 14.0, 2.0, 2.0, 2.0, 11, 22, 33, w, h, zbuf, px)
    assert img.get(0, 5) == (11, 22, 33)
    assert img.get(w - 1, 5) == (11, 22, 33)

    # Triangles overlapping bbox just outside pixel-center sampling (y_start > y_end).
    _rasterize_tri(2.0, -2.0, 8.0, -2.0, 5.0, 0.2, 10.0, 10.0, 10.0, 250, 0, 0, w, h, zbuf, px)
    _rasterize_tri(2.0, h - 0.2, 8.0, h + 2.0, 5.0, h + 2.0, 10.0, 10.0, 10.0, 250, 0, 0, w, h, zbuf, px)
    assert img.get(5, 0) != (250, 0, 0)
    assert img.get(5, h - 1) != (250, 0, 0)

    # Triangle with y2 > y1 where bot_start > y_end (bottom sliver contains no pixel center).
    _rasterize_tri(2.0, 1.0, 8.0, 5.0, 5.0, 5.2, 8.0, 8.0, 8.0, 44, 55, 66, w, h, zbuf, px)
    assert img.get(5, 3) == (44, 55, 66)

    # Sub-pixel horizontal line: in-bounds (draw + occlude) and out-of-bounds row_y == h.
    _rasterize_tri(1.0, 8.1, 6.0, 8.1, 3.0, 8.5, 20.0, 20.0, 20.0, 77, 88, 99, w, h, zbuf, px)
    assert img.get(3, 8) == (77, 88, 99)
    _rasterize_tri(1.0, 8.1, 6.0, 8.1, 3.0, 8.5, 1.0, 1.0, 1.0, 1, 2, 3, w, h, zbuf, px)
    assert img.get(3, 8) == (77, 88, 99)
    _rasterize_tri(1.0, h - 0.1, 6.0, h - 0.1, 3.0, h + 0.5, 30.0, 30.0, 30.0, 123, 0, 0, w, h, zbuf, px)

    # Sub-pixel vertical line: in-bounds (draw + occlude) and out-of-bounds col_x == w.
    _rasterize_tri(9.1, 1.0, 9.5, 1.0, 9.1, 6.0, 20.0, 20.0, 20.0, 31, 41, 51, w, h, zbuf, px)
    assert img.get(9, 3) == (31, 41, 51)
    _rasterize_tri(9.1, 1.0, 9.5, 1.0, 9.1, 6.0, 1.0, 1.0, 1.0, 9, 9, 9, w, h, zbuf, px)
    assert img.get(9, 3) == (31, 41, 51)
    _rasterize_tri(w - 0.1, 1.0, w + 0.5, 1.0, w - 0.1, 6.0, 30.0, 30.0, 30.0, 123, 0, 0, w, h, zbuf, px)

    # Sub-pixel dot / collinear diagonal: in-bounds (draw + occlude) and out-of-bounds centroid.
    _rasterize_tri(10.1, 7.1, 10.6, 7.1, 10.1, 7.6, 20.0, 20.0, 20.0, 61, 71, 81, w, h, zbuf, px)
    assert img.get(10, 7) == (61, 71, 81)
    _rasterize_tri(10.1, 7.1, 10.6, 7.1, 10.1, 7.6, 1.0, 1.0, 1.0, 9, 9, 9, w, h, zbuf, px)
    assert img.get(10, 7) == (61, 71, 81)
    _rasterize_tri(w - 0.1, 7.1, w + 0.4, 7.1, w + 0.4, 7.6, 30.0, 30.0, 30.0, 123, 0, 0, w, h, zbuf, px)


def test_render_degenerate_triangles_and_zero_tiny_extents():
    from tests.mesh_shapes import make_mesh

    # Open mesh containing horizontal, vertical, diagonal, and point-degenerate triangles
    # alongside a valid triangle so facets() succeeds and degenerate primitives are rasterized.
    m = make_mesh(
        [
            (0.0, 0.0, 0.0),
            (20.0, 0.0, 0.0),
            (0.0, 20.0, 0.0),  # valid base tri
            (0.0, 5.0, 2.0),
            (10.0, 5.0, 2.0),
            (20.0, 5.0, 2.0),  # horizontal collinear
            (5.0, 0.0, 2.0),
            (5.0, 10.0, 2.0),
            (5.0, 20.0, 2.0),  # vertical collinear
            (1.0, 1.0, 2.0),
            (10.0, 10.0, 2.0),
            (19.0, 19.0, 2.0),  # diagonal collinear
            (3.0, 3.0, 2.0),  # collapsed point
        ],
        [(0, 1, 2), (3, 4, 5), (6, 7, 8), (9, 10, 11), (12, 12, 12)],
    )
    got = render(m, IDENTITY, 80, 60, view="top", grid=True)
    want = _reference_render(m, IDENTITY, 80, 60, view="top", grid=True)
    assert got.pixels == want.pixels
    assert _count(got, MODEL) > 0

    # Closed mesh with an appended zero-area triangle culls cleanly (vz == 0 <= 0).
    closed_with_degen = box(12.0, 12.0, 12.0)
    closed_with_degen.tris.extend((0, 0, 0))
    assert (
        render(closed_with_degen, IDENTITY, 60, 45, view="iso").pixels
        == render(box(12.0, 12.0, 12.0), IDENTITY, 60, 45, view="iso").pixels
    )

    # Zero-size, 1px-size, non-positive-usable-area margin, and tiny 1e-6 mesh all return safely.
    assert render(box(), IDENTITY, 0, 0).pixels == bytearray()
    assert render(box(), IDENTITY, 0, 5).pixels == bytearray()
    assert render(box(), IDENTITY, 5, 1).pixels == bytearray(bytes(BACKGROUND) * 5)
    assert render(box(), IDENTITY, 40, 30, margin=0.5).pixels == Image.blank(40, 30, BACKGROUND).pixels
    assert render(box(), IDENTITY, 40, 30, margin=0.8).pixels == Image.blank(40, 30, BACKGROUND).pixels
    tiny = render(box(1e-6, 1e-6, 1e-6), IDENTITY, 30, 20, view="iso")
    assert tiny.width == 30 and tiny.height == 20


@pytest.mark.parametrize(
    ("view", "pose"),
    [
        ("front", rotation_about("y", 90)),
        ("front", rotation_about("z", 180)),
        ("side", rotation_about("z", -90)),
        ("top", rotation_about("x", 90)),
    ],
)
def test_render_view_pose_fast_paths_match_reference(view, pose):
    m = box(11.3, 19.7, 29.1)
    got = render(m, pose, 67, 53, view=view, grid=True)
    want = _reference_render(m, pose, 67, 53, view=view, grid=True)
    assert got.pixels == want.pixels
    assert _count(got, MODEL) > 0


def test_render_overhang_contact_and_slope_boundaries():
    import math

    from bambu_cli.mesh.orient import CONTACT_EPS_MM
    from tests.mesh_shapes import make_mesh

    def balanced_overhang_sheet(z_face: float) -> Mesh:
        # Open mesh (vol6 == 0, so facets().closed is False) with:
        # - a tiny anchor at z=0 (sets zmin=0, contributes 0 signed volume from origin)
        # - a downward-facing triangle (nz=-1) at z=z_face: side=20, v6 = -400 * z_face
        # - an upward-facing triangle (nz=+1) at z=2*z_face: side=sqrt(200), v6 = +200 * 2*z_face = +400 * z_face
        s2 = math.sqrt(200.0)
        verts = [
            (0.0, 0.0, 0.0),
            (0.01, 0.0, 0.0),
            (0.0, 0.01, 0.0),
            (0.0, 0.0, z_face),
            (20.0, 0.0, z_face),
            (0.0, 20.0, z_face),
            (25.0, 0.0, 2.0 * z_face),
            (25.0 + s2, 0.0, 2.0 * z_face),
            (25.0, s2, 2.0 * z_face),
        ]
        return make_mesh(verts, [(0, 1, 2), (3, 5, 4), (6, 7, 8)])

    # Flat downward face within CONTACT_EPS_MM of bed is NOT an overhang; above it IS an overhang.
    on_bed = render(balanced_overhang_sheet(CONTACT_EPS_MM * 0.5), IDENTITY, 80, 60, view="top", grid=False)
    raised = render(balanced_overhang_sheet(CONTACT_EPS_MM * 2.0), IDENTITY, 80, 60, view="top", grid=False)
    assert _count(on_bed, OVERHANG) == 0 and _count(on_bed, MODEL) > 0
    assert _count(raised, OVERHANG) > 0

    def sloped_front_wedge(angle_past_vertical_deg: float) -> Mesh:
        # Closed wedge whose front sloped face tilts forward (ny < 0, nz < 0), visible from "front".
        y_top = 20.0 * math.tan(math.radians(angle_past_vertical_deg))
        verts = [
            (0.0, 0.0, 0.0),
            (20.0, 0.0, 0.0),
            (20.0, y_top + 10.0, 0.0),
            (0.0, y_top + 10.0, 0.0),
            (0.0, -y_top, 20.0),
            (20.0, -y_top, 20.0),
            (20.0, y_top + 10.0, 20.0),
            (0.0, y_top + 10.0, 20.0),
        ]
        quads = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (3, 7, 6, 2), (0, 4, 7, 3), (1, 2, 6, 5)]
        tris = [t for a, b, c, d in quads for t in ((a, b, c), (a, c, d))]
        return make_mesh(verts, tris)

    # 45 degrees past vertical is OVERHANG_COS: 55 deg is tinted OVERHANG; 35 deg is MODEL.
    steep_overhang = sloped_front_wedge(55.0)
    shallow_slope = sloped_front_wedge(35.0)
    assert _count(render(steep_overhang, IDENTITY, 80, 60, view="front", grid=False), OVERHANG) > 0
    assert _count(render(shallow_slope, IDENTITY, 80, 60, view="front", grid=False), OVERHANG) == 0


def test_render_viewport_clipping_and_subpixel_edges():
    from tests.mesh_shapes import make_mesh

    # Mesh bounds [-100, 100] x [-100, 100] -> half = 200 * 0.62 + 1 = 125.
    # With view="top", width=100, height=100, margin=-0.75: scale = 1.0, screen = (50 + x, 50 - y).
    # Viewport covers world x in [-50, 50), y in (-50, 50].
    verts = [
        # Bounds anchors at (-100, -100) and (100, 100) plus off-screen triangles on all 4 sides
        (-100.0, -100.0, 0.0),
        (-80.0, -100.0, 0.0),
        (-90.0, -80.0, 0.0),  # off-screen bottom-left
        (80.0, 80.0, 0.0),
        (100.0, 80.0, 0.0),
        (100.0, 100.0, 0.0),  # off-screen top-right
        (-90.0, 0.0, 0.0),
        (-70.0, 0.0, 0.0),
        (-80.0, 10.0, 0.0),  # off-screen left
        (70.0, 0.0, 0.0),
        (90.0, 0.0, 0.0),
        (80.0, 10.0, 0.0),  # off-screen right
        # Diamond spanning outside all four edges (irrational offsets avoid pixel-center ties)
        (0.37, 80.0, 1.0),
        (-80.0, 0.23, 1.0),
        (80.0, -0.19, 1.0),
        (-0.41, -80.0, 1.0),
        # Triangles overlapping viewport bbox just outside pixel centers (y_start > y_end)
        (-10.0, 52.0, 2.0),
        (10.0, 52.0, 2.0),
        (0.0, 49.8, 2.0),
        (-10.0, -52.0, 2.0),
        (10.0, -52.0, 2.0),
        (0.0, -49.8, 2.0),
        # Sub-pixel triangles straddling viewport edges so center falls at y=100 / x=100
        (-5.0, -49.9, 3.0),
        (5.0, -49.9, 3.0),
        (0.0, -50.5, 3.0),  # row_y = 100
        (49.9, -5.0, 3.0),
        (50.5, 0.0, 3.0),
        (49.9, 5.0, 3.0),  # col_x = 100
        (49.9, 0.1, 3.0),
        (50.4, 0.1, 3.0),
        (50.4, 0.4, 3.0),  # dot centroid px_ = 100
    ]
    tris = [
        (0, 1, 2),
        (3, 4, 5),
        (6, 7, 8),
        (9, 10, 11),
        (12, 13, 14),
        (13, 15, 14),
        (16, 18, 17),
        (19, 20, 21),
        (22, 24, 23),
        (25, 26, 27),
        (28, 29, 30),
    ]
    m = make_mesh(verts, tris)
    got = render(m, IDENTITY, 100, 100, view="top", margin=-0.75, grid=True)
    want = _reference_render(m, IDENTITY, 100, 100, view="top", margin=-0.75, grid=True)
    assert got.pixels == want.pixels


def test_bed_grid_step_boundaries():
    # half = max_span * 0.62 + 1.0 transitions from 10 mm to 50 mm at half >= 150
    # and caps line count for huge spans.
    for span in (238.0, 242.0, 5000.0):
        m = box(span, 10.0, 10.0)
        got = render(m, IDENTITY, 90, 70, view="iso", grid=True)
        if span < 1000.0:
            want = _reference_render(m, IDENTITY, 90, 70, view="iso", grid=True)
            assert got.pixels == want.pixels
        else:
            assert got.png()[:8] == b"\x89PNG\r\n\x1a\n"
            assert _count(got, MODEL) > 0


def test_png_and_ansi_output_invariants():
    from bambu_cli.mesh.render import ansi_half_blocks

    for w, h in ((1, 1), (15, 9), (32, 24)):
        img = render(box(), IDENTITY, w, h, view="iso", grid=False)
        chunks = list(_chunks(img.png()))
        assert [k for k, _ in chunks] == [b"IHDR", b"IDAT", b"IEND"]
        ihdr_w, ihdr_h, depth, ctype, comp, filt, inter = struct.unpack(">IIBBBBB", chunks[0][1])
        assert (ihdr_w, ihdr_h, depth, ctype, comp, filt, inter) == (w, h, 8, 2, 0, 0, 0)
        raw = zlib.decompress(chunks[1][1])
        stride = 3 * w
        assert len(raw) == h * (1 + stride)
        for row in range(h):
            off = row * (1 + stride)
            assert raw[off] == 0
            assert raw[off + 1 : off + 1 + stride] == bytes(img.pixels[row * stride : (row + 1) * stride])

        lines = ansi_half_blocks(img)
        assert len(lines) == (h + 1) // 2
        for line in lines:
            assert line.endswith("\x1b[0m")
            assert line.count("\u2580") == w

    assert ansi_half_blocks(Image.blank(0, 4)) == ["\x1b[0m", "\x1b[0m"]
    assert ansi_half_blocks(Image.blank(4, 0)) == []
    one_row = ansi_half_blocks(Image.blank(5, 1, (10, 20, 30)))
    assert one_row == ["\x1b[38;2;10;20;30;48;2;10;20;30m\u2580\u2580\u2580\u2580\u2580\x1b[0m"]
