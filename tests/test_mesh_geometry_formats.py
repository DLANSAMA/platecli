from __future__ import annotations

import math
import os
import struct

import pytest

from bambu_cli.mesh import formats, geometry
from bambu_cli.mesh.formats import load_obj, load_stl, write_stl
from bambu_cli.mesh.geometry import (
    IDENTITY,
    Mesh,
    MeshError,
    apply,
    clean_matrix,
    is_identity,
    matmul,
    normalize,
    rotation_about,
    rotation_between,
)
from tests.mesh_shapes import box, make_mesh

# ---------------------------------------------------------------- geometry


def test_quarter_turns_are_exact():
    assert rotation_about("z", 90) == ((0.0, -1.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0))
    assert rotation_about("x", 180)[1][1] == -1.0
    assert rotation_about("y", -90)[0][2] == -1.0
    assert rotation_about("x", 360) == IDENTITY
    assert apply(rotation_about("z", 90), (1.0, 0.0, 0.0)) == (0.0, 1.0, 0.0)


def test_non_quarter_turn_and_bad_axis():
    m = rotation_about("z", 45)
    assert m[0][0] == pytest.approx(math.sqrt(0.5))
    with pytest.raises(ValueError, match="unknown axis"):
        rotation_about("w", 10)


@pytest.mark.parametrize(
    ("u", "v"),
    [
        ((0, 0, 1), (0, 0, 1)),
        ((0, 0, 1), (0, 0, -1)),
        ((1, 0, 0), (-1, 0, 0)),
        ((0, 1, 0), (0, -1, 0)),
        ((1, 2, 3), (-3, 1, 2)),
        ((0.3, -0.5, 0.8), (0, 0, -1)),
    ],
)
def test_rotation_between_maps_u_to_v(u, v):
    r = rotation_between(u, v)
    got = apply(r, normalize(u))
    for g, w in zip(got, normalize(v), strict=True):
        assert g == pytest.approx(w, abs=1e-9)
    # proper rotation: R R^T = I
    assert is_identity(matmul(r, tuple(zip(*r, strict=True))), 1e-9)


def test_normalize_zero_raises():
    with pytest.raises(ValueError, match="zero"):
        normalize((0.0, 0.0, 0.0))


def test_matmul_applies_right_operand_first():
    a = rotation_about("z", 90)
    b = rotation_about("x", 90)
    assert apply(matmul(a, b), (0.0, 1.0, 0.0)) == apply(a, apply(b, (0.0, 1.0, 0.0)))
    assert apply(matmul(a, b), (0.0, 1.0, 0.0)) != apply(matmul(b, a), (0.0, 1.0, 0.0))
    assert matmul(IDENTITY, a) == a


def test_clean_matrix_and_is_identity():
    noisy = ((1 - 1e-14, 1e-15, 0.0), (0.0, -1 + 1e-14, 0.0), (0.0, 0.0, 0.5))
    assert clean_matrix(noisy) == ((1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, 0.5))
    assert is_identity(IDENTITY)
    assert is_identity(((1 + 1e-12, 0, 0), (0, 1, 0), (0, 0, 1)))
    assert not is_identity(rotation_about("z", 1))


def test_mesh_bounds_size_rotate_translate_projection():
    m = box(10, 20, 30, origin=(1, 2, 3))
    assert m.bounds() == ((1, 2, 3), (11, 22, 33))
    assert m.size() == (10, 20, 30)
    assert m.vertex_count == 8
    assert m.triangle_count == 12
    assert m.projection((0, 0, 1))[:2] == [3, 3]
    t = m.translated((-1, -2, -3))
    assert t.bounds()[0] == (0, 0, 0)
    r = m.rotated(rotation_about("z", 90))
    assert r.size() == (20, 10, 30)
    assert m.size() == (10, 20, 30)  # original untouched


def test_empty_mesh_bounds_raises():
    assert Mesh.empty().triangle_count == 0
    with pytest.raises(MeshError, match="no vertices"):
        Mesh.empty().bounds()


def test_mesh_bounds_cached_and_invalidated_on_append():
    m = Mesh.empty()
    with pytest.raises(MeshError, match="no vertices"):
        m.bounds()

    m.xs.append(1.0)
    m.ys.append(2.0)
    m.zs.append(3.0)
    first = m.bounds()
    assert first == ((1.0, 2.0, 3.0), (1.0, 2.0, 3.0))
    assert m.bounds() is first

    m.xs.append(-4.0)
    m.ys.append(8.0)
    m.zs.append(10.0)
    second = m.bounds()
    assert second == ((-4.0, 2.0, 3.0), (1.0, 8.0, 10.0))
    assert m.bounds() is second


def test_mesh_projection_axis_aligned_and_readonly_fast_paths():
    m = box(10, 20, 30, origin=(1, -2, 3))

    assert m._project_readonly((1.0, 0.0, 0.0)) is m.xs
    assert m._project_readonly((0.0, 1.0, 0.0)) is m.ys
    assert m._project_readonly((0.0, 0.0, 1.0)) is m.zs

    directions = [
        (1.0, 0.0, 0.0),
        (-1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, -1.0, 0.0),
        (0.0, 0.0, 1.0),
        (0.0, 0.0, -1.0),
        (0.25, -0.5, 0.75),
    ]
    for d in directions:
        got = m.projection(d)
        expected = [d[0] * x + d[1] * y + d[2] * z for x, y, z in zip(m.xs, m.ys, m.zs, strict=True)]
        assert isinstance(got, list)
        assert got == pytest.approx(expected)
        assert list(m._project_readonly(d)) == pytest.approx(expected)


def test_facets_closed_box_centroid_and_outward_normals():
    f = box(10, 20, 30, origin=(5, 5, 5)).facets()
    assert f.closed
    assert f.total_area == pytest.approx(2 * (200 + 300 + 600))
    assert f.centroid == pytest.approx((10, 15, 20))
    assert box().facets() is not None
    m = box(10, 20, 30, origin=(5, 5, 5))
    assert m.facets() is m.facets()  # cached
    # first triangle is the bottom face: outward normal is -z
    assert (f.nx[0], f.ny[0], f.nz[0]) == pytest.approx((0, 0, -1))


def test_facets_reversed_winding_still_outward():
    f = box(10, 20, 30, origin=(5, 5, 5), reverse=True).facets()
    assert f.closed
    assert f.centroid == pytest.approx((10, 15, 20))
    assert (f.nx[0], f.ny[0], f.nz[0]) == pytest.approx((0, 0, -1))


def test_facets_open_mesh_uses_area_centroid():
    m = make_mesh([(0, 0, 0), (4, 0, 0), (0, 4, 0)], [(0, 1, 2)])
    f = m.facets()
    assert not f.closed
    assert f.centroid == pytest.approx((4 / 3, 4 / 3, 0))
    assert f.nz[0] == pytest.approx(1)


def test_facets_translated_open_planar_mesh_stays_open_and_unflipped():
    for z in (-10.0, 10.0):
        m = make_mesh([(0, 0, z), (4, 0, z), (0, 4, z)], [(0, 1, 2)])
        f = m.facets()
        assert not f.closed
        assert f.nz[0] == pytest.approx(1)
        assert f.centroid == pytest.approx((4 / 3, 4 / 3, z))


def test_facets_open_nonplanar_tiny_negative_vol6_not_flipped():
    # Two triangles: first defines ref_origin (0,0,0), second gives v6 = -1e-10
    # which is negative yet below the closed-mesh threshold (~1e-9).
    m = make_mesh(
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 1e-10)],
        [(0, 1, 2), (1, 3, 2)],
    )
    f = m.facets()
    assert not f.closed
    assert f.nz[0] == pytest.approx(1)
    assert f.nz[1] == pytest.approx(1)


def test_facets_closed_box_far_from_origin():
    origin = (10000.0, -10000.0, 10000.0)
    expected_centroid = (10005.0, -9990.0, 10015.0)
    for reverse in (False, True):
        f = box(10, 20, 30, origin=origin, reverse=reverse).facets()
        assert f.closed
        assert f.centroid == pytest.approx(expected_centroid)
        assert (f.nx[0], f.ny[0], f.nz[0]) == pytest.approx((0, 0, -1))


def test_facets_degenerate_triangle_has_zero_normal_and_all_degenerate_raises():
    m = make_mesh([(0, 0, 0), (1, 0, 0), (2, 0, 0), (0, 1, 0)], [(0, 1, 2), (0, 1, 3)])
    f = m.facets()
    assert (f.nx[0], f.ny[0], f.nz[0]) == (0.0, 0.0, 0.0)
    flat = make_mesh([(0, 0, 0), (1, 0, 0), (2, 0, 0)], [(0, 1, 2)])
    with pytest.raises(MeshError, match="degenerate"):
        flat.facets()


def test_mesh_vertex_tuples_cached_and_invalidated_on_append():
    m = Mesh.empty()
    empty = m._vertex_tuples()
    assert empty == []
    assert m._vertex_tuples() is empty

    m.xs.append(1.0)
    m.ys.append(2.0)
    m.zs.append(3.0)
    first = m._vertex_tuples()
    assert first == [(1.0, 2.0, 3.0)]
    assert first is not empty
    assert m._vertex_tuples() is first

    # Mutating any single coordinate array invalidates the cached view.
    for attr in ("xs", "ys", "zs"):
        arr = getattr(m, attr)
        arr.append(9.0)
        with pytest.raises(ValueError):
            m._vertex_tuples()
        arr.pop()
        rebuilt = m._vertex_tuples()
        assert rebuilt == [(1.0, 2.0, 3.0)]

    m.xs.append(-4.0)
    m.ys.append(8.0)
    m.zs.append(10.0)
    second = m._vertex_tuples()
    assert second == [(1.0, 2.0, 3.0), (-4.0, 8.0, 10.0)]
    assert second is not first
    assert m._vertex_tuples() is second
    # Non-axis _project_readonly uses the updated cached view.
    assert m.projection((1.0, 2.0, 3.0)) == pytest.approx([14.0, 42.0])


def test_mesh_streaming_projection_extents_match_full_projection():
    m = box(10, 20, 30, origin=(1, -2, 3)).rotated(rotation_about("x", 23.0))
    directions = [
        (1.0, 0.0, 0.0),
        (0.0, -1.0, 0.0),
        (0.25, -0.5, 0.75),
        (-0.6, 0.3, -0.74),
    ]
    for d in directions:
        proj = m.projection(d)
        lo, hi = m._project_extents(d)
        assert lo == pytest.approx(min(proj), abs=1e-12)
        assert hi == pytest.approx(max(proj), abs=1e-12)

    d0, d1 = (0.25, -0.5, 0.75), (-0.6, 0.3, -0.74)
    p0, p1 = m.projection(d0), m.projection(d1)
    lo0, hi0, lo1, hi1 = m._project_extents_pair(d0, d1)
    assert (lo0, hi0) == pytest.approx((min(p0), max(p0)), abs=1e-12)
    assert (lo1, hi1) == pytest.approx((min(p1), max(p1)), abs=1e-12)

    with pytest.raises(MeshError, match="no vertices"):
        Mesh.empty()._project_extents((1.0, 0.0, 0.0))
    with pytest.raises(MeshError, match="no vertices"):
        Mesh.empty()._project_extents_pair((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))


def test_facets_matches_reference_within_1e12_and_preserves_array_types():
    from array import array

    def reference_facets(mesh: Mesh):
        xs, ys, zs, tris = mesh.xs, mesh.ys, mesh.zs, mesh.tris
        ox, oy, oz = xs[tris[0]], ys[tris[0]], zs[tris[0]]
        nx, ny, nz, area = [], [], [], []
        total = vol6 = cvx = cvy = cvz = cax = cay = caz = 0.0
        for t in range(0, len(tris), 3):
            i, j, k = tris[t], tris[t + 1], tris[t + 2]
            ax, ay, az = xs[i], ys[i], zs[i]
            ux, uy, uz = xs[j] - ax, ys[j] - ay, zs[j] - az
            vx, vy, vz = xs[k] - ax, ys[k] - ay, zs[k] - az
            cx, cy, cz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            length = math.sqrt(cx * cx + cy * cy + cz * cz)
            nx.append(cx / length if length > 0.0 else 0.0)
            ny.append(cy / length if length > 0.0 else 0.0)
            nz.append(cz / length if length > 0.0 else 0.0)
            a = 0.5 * length
            area.append(a)
            total += a
            mx, my, mz = (ax + xs[j] + xs[k]) / 3.0, (ay + ys[j] + ys[k]) / 3.0, (az + zs[j] + zs[k]) / 3.0
            cax += a * mx
            cay += a * my
            caz += a * mz
            v6 = (ax - ox) * cx + (ay - oy) * cy + (az - oz) * cz
            vol6 += v6
            cvx += v6 * 0.75 * (mx - ox)
            cvy += v6 * 0.75 * (my - oy)
            cvz += v6 * 0.75 * (mz - oz)
        closed = abs(vol6) > 1e-9 * max(total, 1.0) ** 1.5
        centroid = (
            (ox + cvx / vol6, oy + cvy / vol6, oz + cvz / vol6) if closed else (cax / total, cay / total, caz / total)
        )
        if closed and vol6 < 0.0:
            nx, ny, nz = [-v for v in nx], [-v for v in ny], [-v for v in nz]
        return nx, ny, nz, area, total, centroid, closed

    meshes = [
        box(10, 20, 30, origin=(5, -3, 7)),
        box(10, 20, 30, origin=(10000.0, -10000.0, 10000.0), reverse=True),
        make_mesh([(0, 0, 2), (4, 0, 2), (0, 4, 2), (2, 0, 2)], [(0, 3, 1), (0, 1, 2)]),
    ]
    for m in meshes:
        got = m.facets()
        for buf in (got.nx, got.ny, got.nz, got.area):
            assert isinstance(buf, array) and buf.typecode == "d"
        r_nx, r_ny, r_nz, r_area, r_total, r_centroid, r_closed = reference_facets(m)
        assert got.closed == r_closed
        assert got.total_area == pytest.approx(r_total, abs=1e-12)
        assert got.centroid == pytest.approx(r_centroid, abs=1e-12)
        assert list(got.nx) == pytest.approx(r_nx, abs=1e-12)
        assert list(got.ny) == pytest.approx(r_ny, abs=1e-12)
        assert list(got.nz) == pytest.approx(r_nz, abs=1e-12)
        assert list(got.area) == pytest.approx(r_area, abs=1e-12)


def test_mesh_error_carries_exit_code():
    err = MeshError("boom")
    assert err.exit_code == geometry.EXIT_FILE_ERROR
    assert "boom" in str(err)


# ---------------------------------------------------------------- formats


def _same_triangles(a: Mesh, b: Mesh) -> bool:
    def tris(m):
        return sorted(
            tuple(sorted((m.xs[i], m.ys[i], m.zs[i]) for i in m.tris[t : t + 3])) for t in range(0, len(m.tris), 3)
        )

    return tris(a) == tris(b)


def test_binary_stl_round_trip_and_dedup(tmp_path):
    src = box(10, 20, 30)
    path = str(tmp_path / "box.stl")
    write_stl(path, src)
    assert os.path.getsize(path) == 84 + 50 * 12
    back = load_stl(path)
    assert back.vertex_count == 8
    assert back.triangle_count == 12
    assert back.size() == (10, 20, 30)
    assert _same_triangles(src, back)


def test_write_stl_header_truncated_to_80(tmp_path):
    path = str(tmp_path / "h.stl")
    write_stl(path, box(), header=b"x" * 200)
    with open(path, "rb") as fh:
        head = fh.read(84)
    assert head[:80] == b"x" * 80
    assert struct.unpack("<I", head[80:])[0] == 12


ASCII_TRI = """solid t

 facet normal 0 0 1
  outer loop
   vertex 0 0 0
   vertex 1 0 0
   vertex 0 1 0
  endloop
 endfacet
endsolid t
"""


def test_ascii_stl(tmp_path):
    path = tmp_path / "a.stl"
    path.write_text(ASCII_TRI)
    m = load_stl(str(path))
    assert (m.vertex_count, m.triangle_count) == (3, 1)


def test_ascii_stl_polygon_loop_is_fanned(tmp_path):
    body = "solid q\nouter loop\n" + "".join(f"vertex {x} {y} 0\n" for x, y in [(0, 0), (1, 0), (1, 1), (0, 1)])
    path = tmp_path / "q.stl"
    path.write_text(body + "endloop\nendsolid\n")
    assert load_stl(str(path)).triangle_count == 2


def test_binary_stl_with_solid_header_is_binary(tmp_path):
    path = str(tmp_path / "s.stl")
    write_stl(path, box(), header=b"solid exported by a cad tool")
    assert load_stl(path).triangle_count == 12


def test_truncated_binary_stl(tmp_path):
    path = str(tmp_path / "t.stl")
    write_stl(path, box())
    with open(path, "rb") as fh:
        data = fh.read()
    with open(path, "wb") as fh:
        fh.write(data[:-60])
    with pytest.raises(MeshError, match="truncated"):
        load_stl(path)


def test_binary_stl_with_trailing_bytes_still_loads(tmp_path):
    path = str(tmp_path / "t.stl")
    write_stl(path, box())
    with open(path, "ab") as fh:
        fh.write(b"\0" * 7)
    assert load_stl(path).triangle_count == 12


def test_short_file_falls_to_ascii_and_has_no_triangles(tmp_path):
    path = tmp_path / "tiny.stl"
    path.write_bytes(b"\x00" * 40)
    with pytest.raises(MeshError, match="no triangles"):
        load_stl(str(path))


def test_malformed_ascii_vertices(tmp_path):
    p1 = tmp_path / "m1.stl"
    p1.write_text("solid x\nvertex 1 2\n")
    with pytest.raises(MeshError, match="malformed vertex"):
        load_stl(str(p1))
    p2 = tmp_path / "m2.stl"
    p2.write_text("solid x\nvertex 1 2 abc\n")
    with pytest.raises(MeshError, match="malformed vertex"):
        load_stl(str(p2))


def test_triangle_limit_binary_ascii_obj(tmp_path, monkeypatch):
    path = str(tmp_path / "b.stl")
    write_stl(path, box())
    monkeypatch.setattr(formats, "MAX_TRIANGLES", 5)
    with pytest.raises(MeshError, match="more than 5 triangles"):
        load_stl(path)
    a = tmp_path / "a.stl"
    a.write_text(ASCII_TRI * 8)
    with pytest.raises(MeshError, match="more than"):
        load_stl(str(a))
    o = tmp_path / "o.obj"
    o.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\n" + "f 1 2 3\n" * 8)
    with pytest.raises(MeshError, match="more than"):
        load_obj(str(o))


def test_file_size_limit(tmp_path, monkeypatch):
    path = str(tmp_path / "b.stl")
    write_stl(path, box())
    monkeypatch.setattr(formats, "MAX_MODEL_FILE_BYTES", 100)
    with pytest.raises(MeshError, match="larger than"):
        load_stl(path)
    o = tmp_path / "o.obj"
    o.write_text("v 0 0 0\n" * 50)
    with pytest.raises(MeshError, match="larger than"):
        load_obj(str(o))


def test_obj_face_line_length_is_bounded(tmp_path, monkeypatch):
    from bambu_cli.mesh import formats

    monkeypatch.setattr(formats, "_MAX_OBJ_FACE_LINE", 40)
    p = tmp_path / "long.obj"
    p.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf " + "1 2 3 " * 20 + "\n")
    with pytest.raises(MeshError, match="face line is too long"):
        load_obj(str(p))


def test_obj_quads_negative_indices_and_slash_tokens(tmp_path):
    p = tmp_path / "q.obj"
    p.write_text(
        "# comment\nv 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nvt 0 0\nvn 0 0 1\nf 1/1/1 2/1/1 3/1/1 4//1\nf -4 -3 -2\n"
    )
    m = load_obj(str(p))
    assert (m.vertex_count, m.triangle_count) == (4, 3)
    assert list(m.tris[-3:]) == [0, 1, 2]


@pytest.mark.parametrize(
    ("body", "msg"),
    [
        ("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 0 1 2\n", "does not exist"),
        ("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 4\n", "does not exist"),
        ("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 -4\n", "does not exist"),
        ("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 x\n", "malformed face"),
        ("v 0 0\nf 1 1 1\n", "malformed vertex"),
        ("v 0 0 q\n", "malformed vertex"),
        ("v 0 0 0\nv 1 0 0\nv 0 1 0\n", "no faces"),
    ],
)
def test_obj_errors(tmp_path, body, msg):
    p = tmp_path / "bad.obj"
    p.write_text(body)
    with pytest.raises(MeshError, match=msg):
        load_obj(str(p))


def test_binary_stl_deduplicates_signed_zero_vertices(tmp_path):
    path = tmp_path / "signed_zero.stl"
    rec1 = struct.pack("<12fH", 0.0, 0.0, 1.0, -0.0, 0.0, -0.0, 1.0, -0.0, 0.0, 0.0, 1.0, -0.0, 0)
    rec2 = struct.pack("<12fH", 0.0, 0.0, 1.0, 0.0, -0.0, 0.0, 1.0, 0.0, -0.0, 1.0, 1.0, 0.0, 0)
    path.write_bytes(b"\0" * 80 + struct.pack("<I", 2) + rec1 + rec2)

    mesh = load_stl(str(path))
    assert mesh.triangle_count == 2
    assert mesh.vertex_count == 4
    assert mesh.tris[0] == mesh.tris[3]
    assert mesh.tris[1] == mesh.tris[4]


def test_binary_stl_multi_chunk_round_trip(tmp_path):
    n_tris = formats._STL_WRITE_CHUNK_TRIS + 37
    verts = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0)]
    tris = []
    for k in range(1, n_tris + 1):
        verts.append((float(k), 1.0, float(k % 7)))
        tris.append((0, 1, k + 1))
    src = make_mesh(verts, tris)

    path = str(tmp_path / "multi_chunk.stl")
    write_stl(path, src)
    assert os.path.getsize(path) == 84 + 50 * n_tris

    back = load_stl(path)
    assert back.triangle_count == n_tris
    assert back.vertex_count == src.vertex_count
    assert list(back.xs) == pytest.approx(list(src.xs))
    assert list(back.ys) == pytest.approx(list(src.ys))
    assert list(back.zs) == pytest.approx(list(src.zs))
    assert list(back.tris) == list(src.tris)


def test_cached_facets_propagated_on_rotate_and_translate():
    rot = rotation_about("x", 37)
    shift = (4.5, -2.0, 7.25)

    # Uncached meshes stay uncached across transforms.
    cold = box(10, 20, 30, origin=(1, 2, 3))
    assert cold._facets is None
    assert cold.rotated(rot)._facets is None
    assert cold.translated(shift)._facets is None

    # Identity rotation reuses the cached Facets object directly.
    warm = box(10, 20, 30, origin=(1, 2, 3))
    warm_facets = warm.facets()
    assert warm.rotated(IDENTITY)._facets is warm_facets

    # Cached facets propagate through rotated() and translated() and match fresh recomputation.
    for src in (
        box(10, 20, 30, origin=(1, 2, 3)),
        box(10, 20, 30, origin=(1, 2, 3), reverse=True),
        make_mesh([(0, 0, 0), (4, 0, 0), (0, 4, 0)], [(0, 1, 2)]),
    ):
        src.facets()
        transformed = src.rotated(rot).translated(shift)
        assert transformed._facets is not None
        got = transformed.facets()
        fresh = Mesh(transformed.xs, transformed.ys, transformed.zs, transformed.tris).facets()
        assert got.closed == fresh.closed
        assert got.total_area == pytest.approx(fresh.total_area)
        assert got.centroid == pytest.approx(fresh.centroid)
        assert list(got.area) == pytest.approx(list(fresh.area))
        assert list(got.nx) == pytest.approx(list(fresh.nx))
        assert list(got.ny) == pytest.approx(list(fresh.ny))
        assert list(got.nz) == pytest.approx(list(fresh.nz))


def test_obj_plain_vs_slashed_faces_and_error_lines(tmp_path, monkeypatch):
    plain = tmp_path / "plain.obj"
    slashed = tmp_path / "slashed.obj"
    verts = "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\n"
    plain.write_text(verts + "f 1 2 3\nf 1 3 4\nf -4 -3 -2\n")
    slashed.write_text(verts + "vt 0 0\nvn 0 0 1\nf 1/1/1 2/1/1 3//1\nf 1/1 3/1 4/1\nf -4//1 -3/1/1 -2/1\n")

    m_plain = load_obj(str(plain))
    m_slashed = load_obj(str(slashed))
    assert list(m_plain.xs) == list(m_slashed.xs)
    assert list(m_plain.ys) == list(m_slashed.ys)
    assert list(m_plain.zs) == list(m_slashed.zs)
    assert list(m_plain.tris) == list(m_slashed.tris)

    bad_order = tmp_path / "bad_order.obj"
    bad_order.write_text(verts + "f 0 1 x\n")
    with pytest.raises(MeshError, match="bad_order\\.obj:5: face refers to vertex 0, which does not exist\\."):
        load_obj(str(bad_order))

    bad_plain = tmp_path / "bad_plain.obj"
    bad_plain.write_text(verts + "f 1 2 x\n")
    with pytest.raises(MeshError, match="bad_plain\\.obj:5: malformed face\\."):
        load_obj(str(bad_plain))

    # Two triangles allowed (so up to six vertices): the file's four vertices pass, its three faces do not.
    monkeypatch.setattr(formats, "MAX_TRIANGLES", 2)
    with pytest.raises(MeshError, match="more than 2 triangles"):
        load_obj(str(slashed))


# ------------------------------------------------- BOM, vertex caps, bad numbers

_ASCII_STL = (
    "solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid t\n"
)


def test_ascii_stl_with_a_utf8_bom_is_read_as_ascii(tmp_path):
    path = tmp_path / "bom.stl"
    path.write_bytes(b"\xef\xbb\xbf" + _ASCII_STL.encode())
    assert load_stl(str(path)).triangle_count == 1


def test_ascii_stl_with_a_bom_and_blank_lead_is_ascii(tmp_path):
    path = tmp_path / "bom2.stl"
    path.write_bytes(b"\xef\xbb\xbf  \n" + _ASCII_STL.encode())
    # Padded to the size of an 84-byte binary header so only the BOM handling decides.
    path.write_bytes(path.read_bytes() + b" " * 200)
    assert load_stl(str(path)).triangle_count == 1


def test_obj_with_a_utf8_bom_keeps_its_first_vertex(tmp_path):
    path = tmp_path / "bom.obj"
    path.write_bytes(b"\xef\xbb\xbfv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    mesh = load_obj(str(path))
    assert (mesh.vertex_count, mesh.triangle_count) == (3, 1)


def test_obj_vertices_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(formats, "MAX_TRIANGLES", 2)  # 6 vertices
    path = tmp_path / "many.obj"
    path.write_text("".join(f"v {i} 0 0\n" for i in range(7)) + "f 1 2 3\n")
    with pytest.raises(MeshError, match="more than 6 vertices"):
        load_obj(str(path))


def test_ascii_stl_vertex_lines_are_capped_even_without_facets(tmp_path, monkeypatch):
    monkeypatch.setattr(formats, "MAX_TRIANGLES", 2)
    path = tmp_path / "many.stl"
    path.write_text("solid t\n" + "vertex 1 2 3\n" * 7 + "endsolid t\n")
    with pytest.raises(MeshError, match="more than 6 vertices"):
        load_stl(str(path))


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "1e999"])
def test_obj_non_finite_coordinate_names_the_line(tmp_path, bad):
    path = tmp_path / "nan.obj"
    path.write_text(f"v 0 0 0\nv {bad} 0 0\nv 0 1 0\nf 1 2 3\n")
    with pytest.raises(MeshError) as ei:
        load_obj(str(path))
    msg = str(ei.value)
    assert "nan.obj:2" in msg and "non-finite vertex coordinate" in msg and "NaN and infinity" in msg and bad in msg


def test_obj_arrays_are_typed(tmp_path):
    path = tmp_path / "t.obj"
    path.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    mesh = load_obj(str(path))
    assert list(mesh.tris) == [0, 1, 2] and list(mesh.xs) == [0.0, 1.0, 0.0]
