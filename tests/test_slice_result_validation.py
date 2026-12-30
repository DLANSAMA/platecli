"""Sliced-3MF validation: plate names, non-G-code members, and the size bounds."""

from __future__ import annotations

import zipfile

import pytest

from bambu_cli.mesh import inspect_3mf, is_3mf_sliced, is_unsliced_3mf, plate_number
from bambu_cli.slicer import output as slicer_output
from bambu_cli.slicer.estimate import _gcode_member_sort_key, read_3mf_estimate, sliced_plates

LONG_NUMBER = "9" * 5000


def _zip(path, members: dict[str, bytes | str]):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in members.items():
            zf.writestr(name, body)
    return str(path)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Metadata/plate_1.gcode", 1),
        ("Metadata/plate_9999.gcode", 9999),
        ("Metadata\\plate_12.gcode", 12),
        ("Metadata/plate_0.gcode", None),
        ("Metadata/plate_01.gcode", None),
        ("Metadata/plate_10000.gcode", None),
        (f"Metadata/plate_{LONG_NUMBER}.gcode", None),
        ("Metadata/plate_1.gcode\n", None),
        ("Metadata/plate_1.gcode.md5", None),
        ("Metadata/plate_a.gcode", None),
        ("xMetadata/plate_1.gcode", None),
    ],
)
def test_plate_number_is_canonical_only(name, expected):
    assert plate_number(name) == expected


def test_a_huge_plate_number_in_a_member_name_does_not_raise(tmp_path):
    name = f"Metadata/plate_{LONG_NUMBER}.gcode"
    path = _zip(
        tmp_path / "long.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            name: "G28\n",
            "Metadata/plate_1.gcode": "G28\n",
            "Metadata/slice_info.config": "<config/>",
        },
    )
    assert sliced_plates(path) == [1]
    assert inspect_3mf(path)[1] == [1]
    assert is_3mf_sliced(path) is True
    assert _gcode_member_sort_key(name) == (1, 0, name)
    read_3mf_estimate(path)  # never raises
    read_3mf_estimate(path, plate=1)
    result = slicer_output._validate_sliced_3mf(path)
    assert result.valid is True and result.plates == (1,)


def test_a_package_with_only_a_long_numbered_plate_is_not_sliced(tmp_path):
    path = _zip(
        tmp_path / "long_only.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            f"Metadata/plate_{LONG_NUMBER}.gcode": "G28\n",
        },
    )
    assert sliced_plates(path) == []
    assert is_3mf_sliced(path) is False
    assert slicer_output._validate_sliced_3mf(path).valid is False


def test_trailing_newline_in_a_member_name_is_not_a_plate(tmp_path):
    path = _zip(tmp_path / "nl.3mf", {"Metadata/plate_1.gcode\n": "G28\n"})
    assert sliced_plates(path) == []
    assert is_3mf_sliced(path) is False
    assert is_unsliced_3mf(path) is False


def test_an_empty_plate_member_is_not_a_slice(tmp_path):
    path = _zip(tmp_path / "empty.3mf", {"[Content_Types].xml": "<Types/>", "Metadata/plate_1.gcode": ""})
    assert slicer_output._validate_sliced_3mf(path).valid is False
    path = _zip(
        tmp_path / "one_empty.3mf",
        {"[Content_Types].xml": "<Types/>", "Metadata/plate_1.gcode": "", "Metadata/plate_2.gcode": "G28\n"},
    )
    result = slicer_output._validate_sliced_3mf(path)
    assert result.valid is True and result.plates == (1, 2)


def test_non_gcode_members_are_read_under_a_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(slicer_output, "MAX_3MF_PART_BYTES", 1000)
    ok = _zip(
        tmp_path / "ok.3mf",
        {"[Content_Types].xml": "<Types/>", "Metadata/plate_1.gcode": "G28\n", "Metadata/thumb.png": b"x" * 900},
    )
    assert slicer_output._validate_sliced_3mf(ok).valid is True
    big = _zip(
        tmp_path / "big.3mf",
        {"[Content_Types].xml": "<Types/>", "Metadata/plate_1.gcode": "G28\n", "Metadata/thumb.png": b"x" * 5000},
    )
    assert slicer_output._validate_sliced_3mf(big).valid is False


def test_non_gcode_members_share_one_archive_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(slicer_output, "MAX_3MF_PART_BYTES", 1000)
    monkeypatch.setattr(slicer_output, "MAX_3MF_ARCHIVE_BYTES", 1500)
    path = _zip(
        tmp_path / "many.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "G28\n",
            "Metadata/a.png": b"x" * 900,
            "Metadata/b.png": b"y" * 900,
        },
    )
    assert slicer_output._validate_sliced_3mf(path).valid is False
