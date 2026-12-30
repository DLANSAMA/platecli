"""The default snapshot name never replaces an earlier capture."""

import argparse
import datetime

import pytest

from bambu_cli.commands.snapshot import cmd_snapshot

JPEG = b"\xff\xd8\xff\xd9"
NOW = datetime.datetime(2026, 7, 24, 19, 15, 30, tzinfo=datetime.timezone.utc)


def _snap(output=None, unique=False):
    args = argparse.Namespace(output=output, unique=unique, json=False)
    cmd_snapshot(args, grab_frame=lambda printer: JPEG + b"new", now=NOW)


@pytest.fixture(autouse=True)
def _cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_first_default_capture_uses_the_plain_name(tmp_path):
    _snap()
    assert [p.name for p in tmp_path.iterdir()] == ["printer_snapshot.jpg"]


def test_default_name_that_exists_is_not_replaced(tmp_path):
    (tmp_path / "printer_snapshot.jpg").write_bytes(b"old")
    _snap()
    assert (tmp_path / "printer_snapshot.jpg").read_bytes() == b"old"
    assert (tmp_path / "printer_snapshot_20260724T191530Z.jpg").read_bytes().endswith(b"new")


def test_two_captures_in_one_second_get_distinct_names(tmp_path):
    (tmp_path / "printer_snapshot.jpg").write_bytes(b"old")
    _snap()
    _snap()
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == [
        "printer_snapshot.jpg",
        "printer_snapshot_20260724T191530Z-1.jpg",
        "printer_snapshot_20260724T191530Z.jpg",
    ]


def test_explicit_output_keeps_replacing(tmp_path):
    (tmp_path / "cam.jpg").write_bytes(b"old")
    _snap(output="cam.jpg")
    assert (tmp_path / "cam.jpg").read_bytes().endswith(b"new")
    assert [p.name for p in tmp_path.iterdir()] == ["cam.jpg"]


def test_unique_in_the_same_second_does_not_overwrite(tmp_path):
    _snap(unique=True)
    _snap(unique=True)
    assert len(list(tmp_path.iterdir())) == 2
