from __future__ import annotations

import zipfile

import pytest

from bambu_cli.mesh import threemf
from bambu_cli.mesh.geometry import rotation_about
from bambu_cli.mesh.threemf import (
    BuildItem,
    compose,
    format_transform,
    is_3mf_sliced,
    is_unsliced_3mf,
    item_affine_mm,
    load_3mf,
    parse_transform,
    rewrite_item_transforms,
)
from tests.mesh_shapes import MODEL_REL, box, model_xml, write_3mf

IDENT = "1 0 0 0 1 0 0 0 1 0 0 0"
SHIFT = "1 0 0 0 1 0 0 0 1 100 50 5"


def test_sliced_and_unsliced_detection(tmp_path):
    plain = write_3mf(tmp_path / "plain.3mf", {"1": box()}, [("1", None)])
    sliced = write_3mf(tmp_path / "sliced.3mf", {"1": box()}, [("1", None)], gcode=True)
    assert is_unsliced_3mf(plain) and not is_3mf_sliced(plain)
    assert is_3mf_sliced(sliced) and not is_unsliced_3mf(sliced)
    notzip = tmp_path / "x.3mf"
    notzip.write_bytes(b"not a zip")
    assert not is_3mf_sliced(str(notzip)) and not is_unsliced_3mf(str(notzip))
    assert not is_3mf_sliced(str(tmp_path / "missing.3mf"))
    nomodel = tmp_path / "nomodel.3mf"
    with zipfile.ZipFile(nomodel, "w") as zf:
        zf.writestr("readme.txt", "hi")
    assert not is_unsliced_3mf(str(nomodel))
    assert not is_3mf_sliced(str(nomodel))


def test_load_plain_item_and_transform(tmp_path):
    p = write_3mf(tmp_path / "a.3mf", {"1": box(10, 10, 10)}, [("1", SHIFT)])
    t = load_3mf(p)
    assert t.root_path == "3D/3dmodel.model"
    assert t.unit_mm == 1.0
    assert t.mesh.bounds() == ((100, 50, 5), (110, 60, 15))
    assert len(t.item_meshes) == 1 and t.items[0].printable


def test_item_printable_flag_and_namespaced_attrs(tmp_path):
    xml = (
        '<m:model xmlns:m="http://schemas.microsoft.com/3dmanufacturing/2013/01"><m:resources>'
        '<m:object id="1"><m:mesh><m:vertices><m:vertex x="0" y="0" z="0"/><m:vertex x="1" y="0" z="0"/>'
        '<m:vertex x="0" y="1" z="0"/></m:vertices><m:triangles><m:triangle v1="0" v2="1" v3="2"/>'
        "</m:triangles></m:mesh></m:object></m:resources><m:build>"
        '<m:item m:objectid="1" printable="0"/></m:build></m:model>'
    )
    p = write_3mf(tmp_path / "ns.3mf", {}, [], xml=xml)
    t = load_3mf(p)
    assert not t.items[0].printable
    assert t.mesh.triangle_count == 1


@pytest.mark.parametrize(
    ("unit", "factor"),
    [("inch", 25.4), ("centimeter", 10.0), ("micron", 0.001), ("meter", 1000.0), ("foot", 304.8), (None, 1.0)],
)
def test_unit_scaling(tmp_path, unit, factor):
    p = write_3mf(tmp_path / "u.3mf", {"1": box(1, 2, 3)}, [("1", None)], unit=unit)
    t = load_3mf(p)
    assert t.unit_mm == factor
    assert t.mesh.size() == pytest.approx((1 * factor, 2 * factor, 3 * factor))


def test_unknown_unit_refused(tmp_path):
    p = write_3mf(tmp_path / "u.3mf", {"1": box()}, [("1", None)], unit="parsec")
    with pytest.raises(threemf.MeshError, match="Unknown 3MF unit"):
        load_3mf(p)


def test_components_compose_with_item_transform(tmp_path):
    comp_t = "1 0 0 0 1 0 0 0 1 10 0 0"
    objs = {"1": box(1, 1, 1), "2": [("1", comp_t, None)]}
    p = write_3mf(tmp_path / "c.3mf", objs, [("2", "1 0 0 0 1 0 0 0 1 0 20 0")])
    t = load_3mf(p)
    assert t.mesh.bounds() == ((10, 20, 0), (11, 21, 1))


def test_rotated_component_world_coordinates(tmp_path):
    # 90 degrees about z in 3MF row-vector order: x' = [x y z 1] M
    rot = "0 1 0 -1 0 0 0 0 1 0 0 0"
    p = write_3mf(tmp_path / "r.3mf", {"1": box(10, 2, 1)}, [("1", rot)])
    assert load_3mf(p).mesh.size() == pytest.approx((2, 10, 1))


def test_root_model_from_rels(tmp_path):
    p = write_3mf(tmp_path / "r.3mf", {"1": box()}, [("1", None)], root="Custom/main.model", rels=True)
    assert load_3mf(p).root_path == "Custom/main.model"
    assert is_unsliced_3mf(p)


def test_rels_pointing_nowhere_falls_back_to_default(tmp_path):
    p = tmp_path / "r.3mf"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(
            "_rels/.rels", f'<Relationships><Relationship Target="/gone.model" Type="{MODEL_REL}"/></Relationships>'
        )
        zf.writestr("3D/3dmodel.model", model_xml({"1": box()}, [("1", None)]))
    assert load_3mf(str(p)).root_path == "3D/3dmodel.model"


def test_external_component_part(tmp_path):
    p = tmp_path / "e.3mf"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml({"2": [("1", None, "/3D/Objects/o.model")]}, [("2", None)]))
        zf.writestr("3D/Objects/o.model", model_xml({"1": box(4, 4, 4)}, []))
    assert load_3mf(str(p)).mesh.size() == (4, 4, 4)


def test_doctype_entity_refused(tmp_path):
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE m [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
        '<model xmlns="x"><resources/><build/></model>'
    )
    p = write_3mf(tmp_path / "b.3mf", {}, [], xml=bomb)
    with pytest.raises(threemf.MeshError, match="DTDs"):
        load_3mf(p)


def test_malformed_xml_refused(tmp_path):
    p = write_3mf(tmp_path / "b.3mf", {}, [], xml="<model><oops></model>")
    with pytest.raises(threemf.MeshError, match="not well-formed"):
        load_3mf(p)


def test_oversized_member_refused(tmp_path, monkeypatch):
    p = write_3mf(tmp_path / "big.3mf", {"1": box()}, [("1", None)])
    monkeypatch.setattr(threemf, "MAX_3MF_PART_BYTES", 50)
    with pytest.raises(threemf.MeshError, match="larger than"):
        load_3mf(p)


def test_not_a_zip_and_no_model(tmp_path):
    bad = tmp_path / "bad.3mf"
    bad.write_bytes(b"nope")
    with pytest.raises(threemf.MeshError, match="Not a readable 3MF"):
        load_3mf(str(bad))
    empty = tmp_path / "empty.3mf"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("a.txt", "x")
    with pytest.raises(threemf.MeshError, match="no 3D model part"):
        load_3mf(str(empty))


def test_cycle_and_depth_refused(tmp_path):
    p = write_3mf(tmp_path / "cyc.3mf", {"1": [("2", None, None)], "2": [("1", None, None)]}, [("1", None)])
    with pytest.raises(threemf.MeshError, match="cyclic or too deep"):
        load_3mf(p)
    chain = {str(i): [(str(i + 1), None, None)] for i in range(1, 20)}
    chain["20"] = box()
    p2 = write_3mf(tmp_path / "deep.3mf", chain, [("1", None)])
    with pytest.raises(threemf.MeshError, match="cyclic or too deep"):
        load_3mf(p2)


def test_structural_errors(tmp_path):
    p = write_3mf(tmp_path / "nb.3mf", {"1": box()}, [])
    with pytest.raises(threemf.MeshError, match="no build items"):
        load_3mf(p)
    p = write_3mf(tmp_path / "missing.3mf", {"1": box()}, [("9", None)])
    with pytest.raises(threemf.MeshError, match="does not exist"):
        load_3mf(p)
    p = write_3mf(tmp_path / "nomesh.3mf", {"1": []}, [("1", None)])
    with pytest.raises(threemf.MeshError, match="no triangles"):
        load_3mf(p)


@pytest.mark.parametrize(
    ("fragment", "msg"),
    [
        ('<vertex x="a" y="0" z="0"/>', "Malformed vertex"),
        ('<vertex x="0" y="0"/>', "Malformed vertex"),
        ('<triangle v1="0" v2="x" v3="0"/>', "Malformed triangle"),
        ('<triangle v1="0" v2="1"/>', "Malformed triangle"),
        ('<triangle v1="0" v2="1" v3="7"/>', "vertex that does not exist"),
    ],
)
def test_malformed_mesh_records(tmp_path, fragment, msg):
    verts = '<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
    tri = '<triangle v1="0" v2="1" v3="2"/>'
    inner = (verts + tri + fragment) if fragment.startswith("<triangle") else (fragment + verts + tri)
    xml = (
        '<model xmlns="x"><resources><object id="1"><mesh><vertices>'
        + inner.split("<triangle")[0]
        + "</vertices><triangles><triangle"
        + "<triangle".join(inner.split("<triangle")[1:])
        + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>'
    )
    if fragment.startswith("<vertex"):
        xml = (
            f'<model xmlns="x"><resources><object id="1"><mesh><vertices>{fragment}{verts}</vertices>'
            f'<triangles>{tri}</triangles></mesh></object></resources><build><item objectid="1"/></build></model>'
        )
    p = write_3mf(tmp_path / "m.3mf", {}, [], xml=xml)
    with pytest.raises(threemf.MeshError, match=msg):
        load_3mf(p)


@pytest.mark.parametrize(
    "build_xml",
    ["<item/>", ""],
)
def test_attribute_errors(tmp_path, build_xml):
    xml = f'<model xmlns="x"><resources><object><mesh/></object></resources><build>{build_xml}</build></model>'
    p = write_3mf(tmp_path / "o.3mf", {}, [], xml=xml)
    with pytest.raises(threemf.MeshError, match="no id"):
        load_3mf(p)


def test_component_and_item_without_objectid(tmp_path):
    xml = (
        '<model xmlns="x"><resources><object id="1"><components><component/></components></object></resources></model>'
    )
    with pytest.raises(threemf.MeshError, match="no objectid"):
        load_3mf(write_3mf(tmp_path / "c.3mf", {}, [], xml=xml))
    xml = '<model xmlns="x"><resources/><build><item/></build></model>'
    with pytest.raises(threemf.MeshError, match="no objectid"):
        load_3mf(write_3mf(tmp_path / "i.3mf", {}, [], xml=xml))


def test_triangle_budget(tmp_path, monkeypatch):
    p = write_3mf(tmp_path / "t.3mf", {"1": box()}, [("1", None)])
    real = threemf._PartParser.__init__

    def tiny(self, part, budget, counts=None):
        real(self, part, [5], counts)

    monkeypatch.setattr(threemf._PartParser, "__init__", tiny)
    with pytest.raises(threemf.MeshError, match="more than"):
        load_3mf(p)


@pytest.mark.security
def test_flatten_dag_triangle_budget_refused(tmp_path, monkeypatch):
    # Tiny 12-triangle leaf expanded via an acyclic 4-way component DAG:
    # 12 * 4^3 = 768 flattened triangles, well above the capped budget of 100.
    objs: dict = {"1": box()}
    for obj_id in range(2, 5):
        objs[str(obj_id)] = [(str(obj_id - 1), None, None) for _ in range(4)]
    p = write_3mf(tmp_path / "dag.3mf", objs, [("4", None)])
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 100)
    with pytest.raises(threemf.MeshError, match="more than 100 triangles"):
        load_3mf(p)


@pytest.mark.security
def test_flatten_multi_item_shared_triangle_budget_refused(tmp_path, monkeypatch):
    # Each <item> is 12 triangles (under the cap of 20), but two items total 24 > 20.
    p = write_3mf(tmp_path / "multi.3mf", {"1": box()}, [("1", None), ("1", SHIFT)])
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 20)
    with pytest.raises(threemf.MeshError, match="more than 20 triangles"):
        load_3mf(p)


@pytest.mark.security
def test_flatten_vertex_budget_refused(tmp_path, monkeypatch):
    # 1 triangle with 10 vertices: 2 items = 2 triangles (under cap 5) but 20 vertices > 5 * 3 = 15.
    verts = "".join(f'<vertex x="{i}" y="0" z="0"/>' for i in range(10))
    xml = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        f'<object id="1"><mesh><vertices>{verts}</vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
        '</resources><build><item objectid="1"/><item objectid="1"/></build></model>'
    )
    p = write_3mf(tmp_path / "verts.3mf", {}, [], xml=xml)
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 5)
    with pytest.raises(threemf.MeshError, match="more than 15 vertices"):
        load_3mf(p)


@pytest.mark.security
def test_flatten_empty_leaf_dag_visit_budget_refused(tmp_path, monkeypatch):
    # Empty leaf (0 triangles) referenced by a branching DAG hits the visit cap
    # without ever touching the triangle or vertex counters.
    objs: dict = {"1": []}
    for obj_id in range(2, 6):
        objs[str(obj_id)] = [(str(obj_id - 1), None, None) for _ in range(4)]
    p = write_3mf(tmp_path / "empty_dag.3mf", objs, [("5", None)])
    monkeypatch.setattr(threemf, "_MAX_COMPONENT_VISITS", 50)
    with pytest.raises(threemf.MeshError, match="exceeds 50 component visits"):
        load_3mf(p)


def test_flatten_valid_shared_dag_within_budget(tmp_path, monkeypatch):
    # 12-triangle box referenced twice via a shared component = 24 triangles (exact budget).
    objs: dict = {"1": box(), "2": [("1", None, None), ("1", SHIFT, None)]}
    p = write_3mf(tmp_path / "ok_dag.3mf", objs, [("2", None)])
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 24)
    t = load_3mf(p)
    assert t.mesh.triangle_count == 24


def test_two_items_merge(tmp_path):
    p = write_3mf(tmp_path / "two.3mf", {"1": box(1, 1, 1)}, [("1", None), ("1", "1 0 0 0 1 0 0 0 1 5 0 0")])
    t = load_3mf(p)
    assert len(t.items) == 2 and t.mesh.triangle_count == 24
    assert t.mesh.bounds() == ((0, 0, 0), (6, 1, 1))


def test_transform_parse_format_compose():
    assert parse_transform(None) == threemf.IDENTITY_AFFINE
    assert parse_transform("  ") == threemf.IDENTITY_AFFINE
    aff = parse_transform("0 1 0 -1 0 0 0 0 1 3 4 5")
    assert aff[1] == (3, 4, 5)
    assert parse_transform(format_transform(aff)) == aff
    assert format_transform(threemf.IDENTITY_AFFINE) == IDENT
    for bad in ("1 2 3", "a b c d e f g h i j k l"):
        with pytest.raises(threemf.MeshError, match="Malformed 3MF transform"):
            parse_transform(bad)
    shift = ((rotation_about("z", 0)), (1.0, 0.0, 0.0))
    turn = (rotation_about("z", 90), (0.0, 0.0, 0.0))
    # turn first, then shift: translation untouched
    assert compose(shift, turn)[1] == (1.0, 0.0, 0.0)
    # shift first, then turn: (1,0,0) -> (0,1,0)
    assert compose(turn, shift)[1] == (0.0, 1.0, 0.0)


def test_format_transform_trims_noise():
    text = format_transform((rotation_about("z", 45), (0.1 + 0.2, -1e-15, 2.0)))
    assert text.split()[9:] == ["0.3", "0", "2"]


def test_item_affine_mm():
    item = BuildItem("1", (rotation_about("z", 0), (1.0, 2.0, 3.0)), True)
    assert item_affine_mm(item, 25.4)[1] == pytest.approx((25.4, 50.8, 76.2))


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return {i.filename: zf.read(i) for i in zf.infolist()}


def test_rewrite_replaces_existing_transform(tmp_path):
    src = write_3mf(tmp_path / "s.3mf", {"1": box()}, [("1", SHIFT)])
    dst = str(tmp_path / "d.3mf")
    new = (rotation_about("z", 0), (7.0, 8.0, 9.0))
    rewrite_item_transforms(src, dst, "3D/3dmodel.model", {0: new})
    text = _members(dst)["3D/3dmodel.model"].decode()
    assert 'transform="1 0 0 0 1 0 0 0 1 7 8 9"' in text
    assert SHIFT not in text
    assert load_3mf(dst).mesh.bounds()[0] == (7, 8, 9)


def test_rewrite_inserts_missing_transform_and_keeps_other_members(tmp_path):
    src = write_3mf(tmp_path / "s.3mf", {"1": box()}, [("1", None)], gcode=False, extra={"Extra/blob.bin": bytes(300)})
    dst = str(tmp_path / "d.3mf")
    rewrite_item_transforms(src, dst, "3D/3dmodel.model", {0: (rotation_about("z", 0), (1.0, 2.0, 3.0))})
    a, b = _members(src), _members(dst)
    assert list(a) == list(b)
    for name in a:
        if name != "3D/3dmodel.model":
            assert a[name] == b[name]
    assert b'<item transform="1 0 0 0 1 0 0 0 1 1 2 3" objectid="1"/>' in b["3D/3dmodel.model"]


def test_rewrite_only_selected_item(tmp_path):
    src = write_3mf(tmp_path / "s.3mf", {"1": box()}, [("1", None), ("1", SHIFT)])
    dst = str(tmp_path / "d.3mf")
    rewrite_item_transforms(src, dst, "3D/3dmodel.model", {1: (rotation_about("z", 0), (0.0, 0.0, 0.0))})
    text = _members(dst)["3D/3dmodel.model"].decode()
    assert text.count("transform=") == 1


def test_rewrite_errors(tmp_path):
    src = write_3mf(tmp_path / "s.3mf", {"1": box()}, [("1", None)])
    dst = str(tmp_path / "d.3mf")
    ident = (rotation_about("z", 0), (0.0, 0.0, 0.0))
    with pytest.raises(threemf.MeshError, match="fewer items"):
        rewrite_item_transforms(src, dst, "3D/3dmodel.model", {3: ident})
    with pytest.raises(threemf.MeshError, match="missing"):
        rewrite_item_transforms(src, dst, "nope.model", {0: ident})
    nobuild = write_3mf(tmp_path / "nb.3mf", {}, [], xml="<model/>")
    with pytest.raises(threemf.MeshError, match="no <build>"):
        rewrite_item_transforms(nobuild, dst, "3D/3dmodel.model", {0: ident})
    binary = tmp_path / "bin.3mf"
    with zipfile.ZipFile(binary, "w") as zf:
        zf.writestr("3D/3dmodel.model", b"\xff\xfe\x00")
    with pytest.raises(threemf.MeshError, match="not UTF-8"):
        rewrite_item_transforms(str(binary), dst, "3D/3dmodel.model", {0: ident})


def test_rewrite_refuses_oversized_other_member(tmp_path, monkeypatch):
    src = write_3mf(tmp_path / "s.3mf", {"1": box()}, [("1", None)], extra={"big.bin": bytes(5000)})
    monkeypatch.setattr(threemf, "MAX_MODEL_FILE_BYTES", 4000)
    # model part itself is under the cap, the extra member is not
    with pytest.raises(threemf.MeshError, match="too large to copy"):
        rewrite_item_transforms(
            src, str(tmp_path / "d.3mf"), "3D/3dmodel.model", {0: (rotation_about("z", 0), (0.0, 0.0, 0.0))}
        )


@pytest.mark.security
def test_spoofed_rels_header_fails_cleanly_with_mesh_error_and_orient_load_step(tmp_path):
    import argparse
    import struct

    from bambu_cli import utils
    from bambu_cli.commands.orient import cmd_orient
    from bambu_cli.errors import BambuError

    p = tmp_path / "spoof_rels.3mf"
    rels_body = b"<!-- " + (b"A" * (2 * 1024 * 1024)) + b" -->"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("_rels/.rels", rels_body)
        zf.writestr("3D/3dmodel.model", model_xml({"1": box()}, [("1", None)]))
    raw = bytearray(p.read_bytes())
    lfh = raw.index(b"PK\x03\x04")
    struct.pack_into("<I", raw, lfh + 22, 10)
    cdh = raw.index(b"PK\x01\x02")
    struct.pack_into("<I", raw, cdh + 24, 10)
    p.write_bytes(bytes(raw))

    assert not is_unsliced_3mf(str(p))
    with pytest.raises(threemf.MeshError):
        load_3mf(str(p))

    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    args = argparse.Namespace(file=str(p), json=True, orient=None, face=None, rotate=None, output=None)
    with pytest.raises(BambuError) as excinfo:
        cmd_orient(args)
    failed_step = excinfo.value.failed_step or (utils._LAST_ERROR_PAYLOAD or {}).get("failed_step")
    assert failed_step == "load"


@pytest.mark.security
def test_streaming_bounds_enforce_actual_bytes_when_header_is_small(tmp_path, monkeypatch):
    import io

    p = tmp_path / "rels_big.3mf"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("_rels/.rels", "<Relationships/>")
        zf.writestr("3D/3dmodel.model", model_xml({"1": box()}, [("1", None)]))

    p2 = tmp_path / "model_big.3mf"
    with zipfile.ZipFile(p2, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")

    rels_stream = ("<!-- " + ("A" * 2048) + " -->").encode()
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, *a, **kw: io.BytesIO(rels_stream))
    monkeypatch.setattr(threemf, "_MAX_RELS_BYTES", 512)
    with pytest.raises(threemf.MeshError, match="larger than"):
        load_3mf(str(p))

    # Also verify streaming cap on a .model part parsed via chunked expat loop.
    big_model = model_xml({"1": box()}, [("1", None)]).encode()
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, *a, **kw: io.BytesIO(big_model))
    monkeypatch.setattr(threemf, "MAX_3MF_PART_BYTES", 100)
    with pytest.raises(threemf.MeshError, match="larger than"):
        load_3mf(str(p2))


@pytest.mark.security
def test_cumulative_archive_cap_in_load_3mf_and_rewrite(tmp_path, monkeypatch):
    root_xml = model_xml({"2": [("1", None, "/3D/Objects/o.model")]}, [("2", None)])
    part_xml = model_xml({"1": box(4, 4, 4)}, [])
    p = tmp_path / "multi.3mf"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", root_xml)
        zf.writestr("3D/Objects/o.model", part_xml)
        zf.writestr("Extra/blob.bin", b"X" * 1500)

    # Larger than either individual .model part, smaller than their combined size.
    max_single = max(len(root_xml), len(part_xml))
    monkeypatch.setattr(threemf, "MAX_3MF_ARCHIVE_BYTES", max_single + 50)
    with pytest.raises(threemf.MeshError, match="total decompressed size limit"):
        load_3mf(str(p))

    with pytest.raises(threemf.MeshError, match="total decompressed size limit"):
        rewrite_item_transforms(
            str(p),
            str(tmp_path / "out.3mf"),
            "3D/3dmodel.model",
            {0: (rotation_about("z", 0), (0.0, 0.0, 0.0))},
        )


@pytest.mark.security
def test_corrupt_deflate_in_load_3mf_and_rewrite_raises_mesh_error(tmp_path):
    # Corrupt deflate stream inside 3D/3dmodel.model -> MeshError in load_3mf
    p = tmp_path / "corrupt_model.3mf"
    xml = model_xml({"1": box()}, [("1", None)]) + ("<!-- " + "X" * 4000 + " -->")
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", xml)
    data = bytearray(p.read_bytes())
    start = data.index(b"3D/3dmodel.model") + len(b"3D/3dmodel.model")
    for i in range(start + 10, start + 50):
        data[i] ^= 0xFF
    p.write_bytes(bytes(data))
    with pytest.raises(threemf.MeshError, match="Could not read 3D/3dmodel.model"):
        load_3mf(str(p))

    # Corrupt deflate stream inside an extra member -> MeshError in rewrite_item_transforms
    p2 = tmp_path / "corrupt_extra.3mf"
    incompressible = bytes((i * 73 + 19) % 256 for i in range(1000))
    with zipfile.ZipFile(p2, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", model_xml({"1": box()}, [("1", None)]))
        zf.writestr("Extra/blob.bin", incompressible)
    data2 = bytearray(p2.read_bytes())
    start2 = data2.index(b"Extra/blob.bin") + len(b"Extra/blob.bin")
    for i in range(start2 + 10, start2 + 50):
        data2[i] ^= 0xFF
    p2.write_bytes(bytes(data2))
    with pytest.raises(threemf.MeshError, match="Could not read Extra/blob.bin"):
        rewrite_item_transforms(
            str(p2),
            str(tmp_path / "out.3mf"),
            "3D/3dmodel.model",
            {0: (rotation_about("z", 0), (0.0, 0.0, 0.0))},
        )

    # Non-zip source -> MeshError in rewrite_item_transforms
    notzip = tmp_path / "notzip.3mf"
    notzip.write_bytes(b"not a zip")
    with pytest.raises(threemf.MeshError, match="Not a readable 3MF"):
        rewrite_item_transforms(
            str(notzip),
            str(tmp_path / "out2.3mf"),
            "3D/3dmodel.model",
            {0: (rotation_about("z", 0), (0.0, 0.0, 0.0))},
        )


def test_rewrite_preserves_directory_entries(tmp_path):
    p = tmp_path / "with_dir.3mf"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/", b"")
        zf.writestr("3D/3dmodel.model", model_xml({"1": box()}, [("1", None)]))
    dst = str(tmp_path / "out_dir.3mf")
    rewrite_item_transforms(str(p), dst, "3D/3dmodel.model", {0: (rotation_about("z", 0), (1.0, 2.0, 3.0))})
    with zipfile.ZipFile(dst) as zf:
        assert "Metadata/" in zf.namelist()


def test_flatten_fast_paths_identity_translated_rotated_and_multi_item(tmp_path):
    # Identity item, partial-axis translation, full translation, and 90-deg Z rotation + translation.
    ident_path = write_3mf(tmp_path / "ident.3mf", {"1": box(2, 3, 4)}, [("1", None)])
    ident = load_3mf(ident_path)
    assert ident.mesh.triangle_count == 12
    assert ident.mesh.bounds() == ((0, 0, 0), (2, 3, 4))

    partial_shift = "1 0 0 0 1 0 0 0 1 0 15 0"
    trans_path = write_3mf(tmp_path / "trans.3mf", {"1": box(2, 3, 4)}, [("1", partial_shift)])
    trans = load_3mf(trans_path)
    assert trans.mesh.triangle_count == 12
    assert trans.mesh.bounds() == ((0, 15, 0), (2, 18, 4))

    rot_shift = "0 1 0 -1 0 0 0 0 1 10 20 30"
    rot_path = write_3mf(tmp_path / "rot.3mf", {"1": box(10, 2, 1)}, [("1", rot_shift)])
    rot = load_3mf(rot_path)
    assert rot.mesh.triangle_count == 12
    lo, hi = rot.mesh.bounds()
    assert lo == pytest.approx((8, 20, 30))
    assert hi == pytest.approx((10, 30, 31))

    # Multi-item combining identity, translated, and rotated placements of a shared object.
    multi_path = write_3mf(
        tmp_path / "multi_fast.3mf",
        {"1": box(2, 3, 4)},
        [("1", None), ("1", partial_shift), ("1", "0 1 0 -1 0 0 0 0 1 10 0 0")],
    )
    multi = load_3mf(multi_path)
    assert len(multi.item_meshes) == 3
    assert multi.mesh.triangle_count == 36
    lo, hi = multi.mesh.bounds()
    assert lo == pytest.approx((0, 0, 0))
    assert hi == pytest.approx((10, 18, 4))


def test_namespaced_and_mixed_prefix_vertices_and_triangles(tmp_path):
    xml = (
        '<m:model xmlns:m="http://schemas.microsoft.com/3dmanufacturing/2013/01" '
        'xmlns:alt="http://schemas.microsoft.com/3dmanufacturing/2013/01">'
        "<m:resources>"
        '<m:object m:id="1"><m:mesh>'
        '<m:vertices><m:vertex x="0" y="0" z="0"/><alt:vertex x="2" y="0" z="0"/><m:vertex x="0" y="3" z="0"/></m:vertices>'
        '<m:triangles><m:triangle v1="0" v2="1" v3="2"/><alt:triangle v1="0" v2="2" v3="1"/></m:triangles>'
        "</m:mesh></m:object>"
        "</m:resources>"
        '<m:build><m:item m:objectid="1" m:transform="1 0 0 0 1 0 0 0 1 5 6 7"/></m:build>'
        "</m:model>"
    )
    p = write_3mf(tmp_path / "mixed_ns.3mf", {}, [], xml=xml)
    t = load_3mf(p)
    assert t.mesh.triangle_count == 2
    assert t.mesh.bounds() == ((5, 6, 7), (7, 9, 7))


def test_empty_sections_stray_elements_and_post_build_items(tmp_path):
    # Empty <vertices>/<triangles> on object 1, stray <metadata> after </triangles>,
    # object 2 immediately after </object>, and a stray <item> after </build> that must be ignored.
    xml = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        '<object id="1"><mesh><vertices/><triangles/></mesh><metadata name="note">ok</metadata></object>'
        '<object id="2"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="4" y="0" z="0"/><vertex x="0" y="5" z="0"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles>'
        "</mesh></object>"
        "</resources>"
        '<build><item objectid="2"/></build>'
        '<extra><item objectid="999"/></extra>'
        "</model>"
    )
    p = write_3mf(tmp_path / "edge_sections.3mf", {}, [], xml=xml)
    t = load_3mf(p)
    assert len(t.items) == 1
    assert t.mesh.triangle_count == 1
    assert t.mesh.bounds() == ((0, 0, 0), (4, 5, 0))


def test_external_part_without_build_syncs_triangle_budget(tmp_path, monkeypatch):
    # External parts end right after </triangles></mesh></object></resources></model> (no <build>),
    # so the shared parse budget must still be synced across multiple external parts.
    part_a = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        '<object id="1"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="2" v3="1"/></triangles>'
        "</mesh></object></resources></model>"
    )
    part_b = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        '<object id="1"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="2" v3="1"/></triangles>'
        "</mesh></object></resources></model>"
    )
    root_xml = model_xml(
        {"root": [("1", None, "/3D/Objects/a.model"), ("1", SHIFT, "/3D/Objects/b.model")]},
        [("root", None)],
    )
    p = tmp_path / "multi_ext.3mf"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("3D/3dmodel.model", root_xml)
        zf.writestr("3D/Objects/a.model", part_a)
        zf.writestr("3D/Objects/b.model", part_b)

    # 2 + 2 = 4 triangles succeeds when MAX_TRIANGLES == 4, and fails when MAX_TRIANGLES == 3.
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 4)
    t = load_3mf(str(p))
    assert t.mesh.triangle_count == 4

    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 3)
    with pytest.raises(threemf.MeshError, match="more than 3 triangles"):
        load_3mf(str(p))


def test_negative_and_out_of_range_indices_in_shared_component_dag(tmp_path):
    bad_neg = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/2013/01"><resources>'
        '<object id="1"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>'
        '<triangles><triangle v1="-1" v2="1" v3="2"/></triangles>'
        "</mesh></object>"
        '<object id="2"><components><component objectid="1"/><component objectid="1" transform="'
        + SHIFT
        + '"/></components></object>'
        '</resources><build><item objectid="2"/></build></model>'
    )
    p = write_3mf(tmp_path / "neg_dag.3mf", {}, [], xml=bad_neg)
    with pytest.raises(threemf.MeshError, match="A triangle in object 1 refers to a vertex that does not exist."):
        load_3mf(p)


def test_load_3mf_skips_per_vertex_and_per_triangle_end_element_handlers(tmp_path, monkeypatch):
    real_safe_parser = threemf._safe_parser
    end_calls: list[str] = []

    class _TrackingParser:
        def __init__(self, inner):
            self._inner = inner

        @property
        def StartElementHandler(self):
            return self._inner.StartElementHandler

        @StartElementHandler.setter
        def StartElementHandler(self, fn):
            self._inner.StartElementHandler = fn

        @property
        def EndElementHandler(self):
            return self._inner.EndElementHandler

        @EndElementHandler.setter
        def EndElementHandler(self, fn):
            if fn is None:
                self._inner.EndElementHandler = None
            else:

                def tracked(name: str) -> None:
                    end_calls.append(name)
                    fn(name)

                self._inner.EndElementHandler = tracked

        def Parse(self, data, isfinal=False):
            return self._inner.Parse(data, isfinal)

    monkeypatch.setattr(threemf, "_safe_parser", lambda: _TrackingParser(real_safe_parser()))

    p = write_3mf(tmp_path / "track.3mf", {"1": box(10, 10, 10)}, [("1", None)])
    t = load_3mf(p)
    assert t.mesh.triangle_count == 12
    assert "vertex" not in end_calls
    assert "triangle" not in end_calls
    assert "vertices" not in end_calls
    assert "triangles" not in end_calls
    assert end_calls == ["item", "build"]
