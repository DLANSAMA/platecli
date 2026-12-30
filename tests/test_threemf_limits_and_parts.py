"""3MF reading: element caps while parsing, and which parts count as geometry."""

from __future__ import annotations

import zipfile

import pytest

from bambu_cli.mesh import threemf
from bambu_cli.mesh.threemf import load_3mf
from tests.mesh_shapes import CORE_NS, box, model_xml, write_3mf

SETTINGS = "Metadata/model_settings.config"


def _config(*parts: tuple[str, str], obj: str = "10") -> bytes:
    inner = "".join(f'<part id="{pid}" subtype="{sub}"><metadata key="name" value="p"/></part>' for pid, sub in parts)
    return f'<?xml version="1.0"?><config><object id="{obj}"><metadata key="name" value="o"/>{inner}</object></config>'.encode()


def _assembly(tmp_path, config: bytes | None, *, kinds: dict[str, str] | None = None):
    """Object 10 is built from object 1 (a 10 mm cube), 2 (a 100 mm cube) and 3 (a 50 mm cube)."""
    objects = {
        "1": box(10, 10, 10),
        "2": box(100, 100, 100),
        "3": box(50, 50, 50),
        "10": [("1", None, None), ("2", None, None), ("3", None, None)],
    }
    xml = model_xml(objects, [("10", None)])
    extra = {SETTINGS: config} if config is not None else {}
    return write_3mf(tmp_path / "asm.3mf", {}, [], xml=xml, extra=extra)


def _height(model) -> float:
    return max(model.mesh.zs) - min(model.mesh.zs)


def test_without_project_settings_every_component_counts(tmp_path):
    assert _height(load_3mf(_assembly(tmp_path, None))) == 100


@pytest.mark.parametrize(
    "subtype", ["modifier_part", "negative_part", "support_blocker", "support_enforcer", "precise_seam_left", "odd_new"]
)
def test_a_part_that_is_not_a_model_part_is_not_geometry(tmp_path, subtype):
    config = _config(("1", "normal_part"), ("2", subtype), ("3", "normal_part"))
    model = load_3mf(_assembly(tmp_path, config))
    assert _height(model) == 50
    assert model.mesh.triangle_count == 24


def test_only_normal_parts_count_when_all_others_are_modifiers(tmp_path):
    config = _config(("1", "normal_part"), ("2", "modifier_part"), ("3", "negative_part"))
    assert _height(load_3mf(_assembly(tmp_path, config))) == 10


def test_a_part_without_a_subtype_counts(tmp_path):
    config = b'<config><object id="10"><part id="2"/></object></config>'
    assert _height(load_3mf(_assembly(tmp_path, config))) == 100


def test_settings_for_another_object_do_not_apply(tmp_path):
    config = _config(("2", "modifier_part"), obj="99")
    assert _height(load_3mf(_assembly(tmp_path, config))) == 100


def test_unreadable_settings_fall_back_to_counting_everything(tmp_path):
    assert _height(load_3mf(_assembly(tmp_path, b"<config><object"))) == 100


def test_settings_with_a_doctype_are_not_trusted(tmp_path):
    config = b'<!DOCTYPE c [<!ENTITY e "x">]><config><object id="10"><part id="2" subtype="modifier_part"/></object></config>'
    assert _height(load_3mf(_assembly(tmp_path, config))) == 100


def test_a_part_in_an_external_model_file_is_excluded_by_its_id(tmp_path):
    sub = model_xml({"1": box(10, 10, 10), "2": box(80, 80, 80)}, [])
    root = (
        f'<model xmlns="{CORE_NS}" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">'
        '<resources><object id="10" type="model"><components>'
        '<component p:path="/3D/Objects/o.model" objectid="1"/>'
        '<component p:path="/3D/Objects/o.model" objectid="2"/>'
        '</components></object></resources><build><item objectid="10"/></build></model>'
    )
    path = write_3mf(
        tmp_path / "ext.3mf",
        {},
        [],
        xml=root,
        extra={"3D/Objects/o.model": sub.encode(), SETTINGS: _config(("1", "normal_part"), ("2", "negative_part"))},
    )
    assert _height(load_3mf(path)) == 10


@pytest.mark.parametrize("kind", ["support", "solidsupport", "surface"])
def test_an_object_of_a_non_model_type_is_not_geometry(tmp_path, kind):
    xml = model_xml({"1": box(10, 10, 10), "2": box(50, 50, 50)}, [("1", None), ("2", None)])
    xml = xml.replace('<object id="2" type="model">', f'<object id="2" type="{kind}">')
    path = write_3mf(tmp_path / "t.3mf", {}, [], xml=xml)
    assert _height(load_3mf(path)) == 10


def test_a_build_with_only_non_model_objects_has_nothing_to_orient(tmp_path):
    xml = model_xml({"1": box()}, [("1", None)]).replace('type="model"', 'type="support"')
    with pytest.raises(threemf.MeshError, match="no triangles"):
        load_3mf(write_3mf(tmp_path / "s.3mf", {}, [], xml=xml))


# --- caps counted while parsing ------------------------------------------------


def _vertices_only(n: int) -> str:
    verts = "".join(f'<vertex x="{i}" y="0" z="0"/>' for i in range(n))
    return (
        f'<model xmlns="{CORE_NS}"><resources><object id="1"><mesh><vertices>{verts}</vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources>'
        '<build><item objectid="1"/></build></model>'
    )


@pytest.mark.security
def test_vertices_are_capped_while_parsing_not_after(tmp_path, monkeypatch):
    # One triangle, so the later flatten check would pass; only the parse-time count catches 40 vertices.
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 5)
    path = write_3mf(tmp_path / "v.3mf", {}, [], xml=_vertices_only(40))
    with pytest.raises(threemf.MeshError, match="more than 15 vertices"):
        load_3mf(path)


@pytest.mark.security
def test_the_vertex_cap_is_shared_by_all_model_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(threemf, "MAX_TRIANGLES", 5)  # 15 vertices in all
    part = _vertices_only(8)  # 8 vertices each, one triangle
    root = (
        f'<model xmlns="{CORE_NS}" xmlns:p="x"><resources><object id="9"><components>'
        '<component p:path="/3D/a.model" objectid="1"/><component p:path="/3D/b.model" objectid="1"/>'
        '</components></object></resources><build><item objectid="9"/></build></model>'
    )
    path = write_3mf(
        tmp_path / "s.3mf", {}, [], xml=root, extra={"3D/a.model": part.encode(), "3D/b.model": part.encode()}
    )
    with pytest.raises(threemf.MeshError, match="vertices"):
        load_3mf(path)


@pytest.mark.security
@pytest.mark.parametrize(
    ("attr", "body", "label"),
    [
        (
            "_MAX_OBJECTS",
            "<resources>" + '<object id="{i}"/>' * 8 + '</resources><build><item objectid="1"/></build>',
            "objects",
        ),
        (
            "_MAX_COMPONENTS",
            '<resources><object id="1"><components>'
            + '<component objectid="2"/>' * 8
            + '</components></object><object id="2"/></resources><build><item objectid="1"/></build>',
            "components",
        ),
        (
            "_MAX_BUILD_ITEMS",
            '<resources><object id="1"/></resources><build>' + '<item objectid="1"/>' * 8 + "</build>",
            "build items",
        ),
    ],
)
def test_element_counts_are_capped_while_parsing(tmp_path, monkeypatch, attr, body, label):
    monkeypatch.setattr(threemf, attr, 5)
    if attr == "_MAX_OBJECTS":
        body = (
            "<resources>"
            + "".join(f'<object id="{i}"/>' for i in range(8))
            + '</resources><build><item objectid="1"/></build>'
        )
    xml = f'<model xmlns="{CORE_NS}">{body}</model>'
    path = write_3mf(tmp_path / "c.3mf", {}, [], xml=xml)
    with pytest.raises(threemf.MeshError, match=f"more than 5 {label}"):
        load_3mf(path)


def test_a_triangle_index_beyond_64_bits_is_malformed(tmp_path):
    xml = (
        f'<model xmlns="{CORE_NS}"><resources><object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/></vertices>'
        f'<triangles><triangle v1="0" v2="0" v3="{10**30}"/></triangles></mesh></object></resources>'
        '<build><item objectid="1"/></build></model>'
    )
    with pytest.raises(threemf.MeshError, match="Malformed triangle"):
        load_3mf(write_3mf(tmp_path / "big.3mf", {}, [], xml=xml))


def test_a_model_part_over_the_part_cap_is_refused_but_other_members_may_be_larger(tmp_path, monkeypatch):
    path = write_3mf(tmp_path / "p.3mf", {"1": box()}, [("1", None)], extra={"Metadata/big.bin": b"x" * 5000})
    monkeypatch.setattr(threemf, "MAX_3MF_PART_BYTES", 2000)
    assert load_3mf(path).mesh.triangle_count == 12
    monkeypatch.setattr(threemf, "MAX_3MF_PART_BYTES", 100)
    with pytest.raises(threemf.MeshError, match="larger than"):
        load_3mf(path)


def test_the_part_cap_is_well_below_the_old_limit_and_above_big_real_models():
    from bambu_cli.mesh.formats import MAX_MODEL_FILE_BYTES
    from bambu_cli.ziputil import MAX_3MF_PART_BYTES

    assert MAX_3MF_PART_BYTES == 256 * 1024 * 1024
    assert MAX_3MF_PART_BYTES < MAX_MODEL_FILE_BYTES
    # 2 million triangles at roughly 70 bytes each, plus their vertices, fits with room to spare.
    assert MAX_3MF_PART_BYTES > 2_000_000 * 70 * 1.5


# --- the auto-orient size limit counts what a 3MF unpacks to -----------------------


def test_the_analysis_size_of_a_3mf_is_its_unpacked_models(tmp_path):
    from bambu_cli.slicer import orientation

    path = tmp_path / "z.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", "<m>" + "x" * 100_000 + "</m>")
        zf.writestr("Metadata/thumb.png", b"y" * 50_000)
    assert path.stat().st_size < 2_000
    assert orientation._analysis_bytes(str(path)) == 100_007
    stl = tmp_path / "a.stl"
    stl.write_bytes(b"x" * 123)
    assert orientation._analysis_bytes(str(stl)) == 123
    bad = tmp_path / "bad.3mf"
    bad.write_bytes(b"not a zip")
    assert orientation._analysis_bytes(str(bad)) == 9


def test_a_small_archive_that_unpacks_big_is_not_analysed_by_default(tmp_path, monkeypatch):
    from bambu_cli.slicer import orientation

    path = tmp_path / "z.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", "<m>" + "x" * 100_000 + "</m>")
    assert path.stat().st_size < 1_000
    monkeypatch.setattr(orientation, "AUTO_ANALYSIS_MAX_BYTES", 10_000)
    model, why = orientation._load_for_default(str(path), "z.3mf")
    assert model is None and "too big" in why
